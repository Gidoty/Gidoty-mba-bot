"""The take-profit layer at work (docs/safety/take_profit_management.md): reads the trade, keeps one row per level, and asks lifecycle.py for the exchange calls. Decisions live in take_profit.py.

Entry points (each never raises into the trading cycle):
  manage_live(ctx, trade, ...)    a LIVE or DEMO Futures trade: journal only, or orders and stop moves, depending on the mode and the trade's kind (take_profit.mode_for).
  manage_paper(session, ...)      a PAPER trade: the same levels, simulated at the price of the round.
  close_rows(session, trade, ...) called when a trade is recorded closed: rows still open become `skipped` (trade_closed).
  paper_partial_total(...)        what the partial closes of a PAPER trade already realised (added to its final result by the paper close sites).

Nothing here opens a position, reads an entry rule, or touches an account that is not in the mode that allows it.
"""
from __future__ import annotations

import logging
import weakref
from datetime import datetime, timezone
from typing import Awaitable, Callable

from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm import Session

from . import lifecycle, protection_guard, take_profit as tp
from . import venue as venue_mod
from .config import Settings
from .indicators import atr as atr_series
from .profit_protect import advance_peak, cost_buffer as assumed_cost_buffer, is_better
from .models import (
    TP_FAILED,
    TP_FILLED,
    TP_MERGED,
    TP_PENDING,
    TP_SENT,
    TP_SKIPPED,
    TP_TERMINAL,
    TRADE_OPEN,
    PROTECTION_PROTECTED,
    TakeProfitSetting,
    Trade,
    TradeTpLevel,
)

logger = logging.getLogger(__name__)

MAX_ORDER_ATTEMPTS = 3
_TRAIL_MOVES: dict[str, int] = {}  # trade id -> time (ms) of the last trailing move (in memory, only to space the moves out; one extra move is possible after a restart)
_READY_ENGINES: "weakref.WeakSet" = weakref.WeakSet()  # engines on which both tables were seen (a positive answer is cached; a missing table is asked again)


# --- small helpers ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def tables_ready(session: Session) -> bool:
    """True when the migration has been run (both tables exist). Never raises. With the tables missing the layer does nothing, whatever the mode."""
    try:
        bind = session.get_bind()
        if bind in _READY_ENGINES:
            return True
        names = set(sa_inspect(bind).get_table_names())
        if {"trade_tp_levels", "take_profit_settings"} <= names:
            _READY_ENGINES.add(bind)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def atr_of(candles: list, period: int) -> float | None:
    """The last ATR of a candle list (the live paths pass the candles they already hold), or None."""
    try:
        values = atr_series([c.high for c in candles], [c.low for c in candles], [c.close for c in candles], period)
        for v in reversed(values):
            if v is not None:
                return float(v)
    except Exception:  # noqa: BLE001
        pass
    return None


def resolve_config(session: Session, account_id: str, settings: Settings) -> tp.Config | None:
    """The account's own config when it has one (an invalid stored config is logged and ignored: the layer then does nothing for that account), else the global preset, else None."""
    try:
        row = session.get(TakeProfitSetting, account_id)
    except Exception:  # noqa: BLE001
        row = None
    if row is not None:
        try:
            return tp.parse_config(row.config)
        except tp.ConfigError as exc:
            if protection_guard.should_alert(account_id, "-", "tp_bad_config", now=datetime.now(timezone.utc), repeat_hours=24.0):
                logger.warning("take_profit: account %s has an invalid take-profit config (%s); the layer does nothing for it", account_id, exc)
            return None
    return tp.preset(settings.take_profit_preset)


def rows_of(session: Session, trade_id: str) -> list[TradeTpLevel]:
    return list(session.execute(select(TradeTpLevel).where(TradeTpLevel.trade_id == trade_id).order_by(TradeTpLevel.level)).scalars())


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _tid(trade: Trade) -> str:
    return str(trade.id)


def _expected_remaining(trade: Trade, rows: list[TradeTpLevel]) -> float:
    done = sum((r.filled_qty or 0.0) for r in rows if r.state == TP_FILLED)
    return max(trade.quantity - done, 0.0)


def _next_pending(rows: list[TradeTpLevel], level: int) -> TradeTpLevel | None:
    for r in rows:
        if r.level > level and r.state in (TP_PENDING,):
            return r
    return None


def _backed_off(row: TradeTpLevel, now: datetime) -> bool:
    if (row.attempts or 0) <= 0 or row.updated_at is None:
        return False
    wait = lifecycle.move_backoff_seconds(row.attempts)
    return (now - _aware(row.updated_at)).total_seconds() < wait


def _ensure_rows(session: Session, trade: Trade, cfg: tp.Config, *, step: float, min_qty: float, min_notional: float | None, now: datetime) -> list[TradeTpLevel] | None:
    """The trade's level rows, written (and committed) before any order. None when the targets cannot be measured (no initial stop for an R target)."""
    rows = rows_of(session, _tid(trade))
    if rows:
        return rows
    r = tp.risk_distance(trade.entry_price, trade.initial_stop_price)
    prices = []
    for lv in cfg.levels:
        price = tp.target_price(trade.side, trade.entry_price, r, cfg, lv)
        if price is None:
            return None
        prices.append(price)
    plan = tp.plan_quantities(trade.quantity, cfg, prices, step=step, min_qty=min_qty, min_notional=min_notional)
    for i, (lv, price, pl) in enumerate(zip(cfg.levels, prices, plan), start=1):
        session.add(TradeTpLevel(
            trade_id=_tid(trade), level=i, target_kind=cfg.target_kind, target_value=lv.target, target_price=price, close_pct=lv.close_pct, stop_action=lv.stop_action,
            planned_qty=pl.qty, state=pl.state if pl.state != "pending" else TP_PENDING, reason=pl.reason, attempts=0,
            stop_state="none_needed" if lv.stop_action == tp.STOP_NONE else "pending", created_at=now, updated_at=now,
        ))
    session.commit()
    return rows_of(session, _tid(trade))


def close_rows(session: Session, trade: Trade, settings: Settings, *, reason: str = "trade_closed") -> None:
    """The trade has been recorded closed: every row that is not final becomes `skipped`. Never raises; does nothing while the mode is off and no table was ever seen."""
    try:
        if settings.take_profit_mode == tp.MODE_OFF and session.get_bind() not in _READY_ENGINES:
            return
        if not tables_ready(session):
            return
        changed = False
        for row in rows_of(session, _tid(trade)):
            if row.state not in TP_TERMINAL:
                row.state, row.reason = TP_SKIPPED, reason
                changed = True
        if changed:
            session.commit()
    except Exception:  # noqa: BLE001
        try:
            logger.warning("take_profit: could not close the level rows of trade %s", _tid(trade))
            if not session.is_active:
                session.rollback()
        except Exception:  # noqa: BLE001
            pass


def paper_partial_total(session: Session, trade: Trade, settings: Settings) -> float:
    """The realised result of the partial closes of a PAPER trade so far (0.0 when there are none, the mode is off, or the tables are missing). Added to the trade's final result by the paper close sites."""
    try:
        if settings is None or settings.take_profit_mode == tp.MODE_OFF or not tables_ready(session):
            return 0.0
        return float(sum((r.net_pnl or 0.0) for r in rows_of(session, _tid(trade)) if r.state == TP_FILLED))
    except Exception:  # noqa: BLE001
        return 0.0


# --- observe: journal only -------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def _observe(trade: Trade, cfg: tp.Config, *, kind: str, price: float, now: datetime, step: float, min_qty: float, min_notional: float | None, buffer: float, atr: float | None, account_id: str) -> None:
    """Write what the layer would do now, one journal line per level (repeated at most once per level and trade in 24 hours). Sends nothing and writes nothing to the database."""
    r = tp.risk_distance(trade.entry_price, trade.initial_stop_price)
    prices = [tp.target_price(trade.side, trade.entry_price, r, cfg, lv) for lv in cfg.levels]
    if any(p is None for p in prices):
        if protection_guard.should_alert(account_id, "-", f"observe:{_tid(trade)}:no_r", now=now, repeat_hours=24.0):
            logger.info(tp.journal_line(mode="observe", kind=kind, trade=_tid(trade), level=0, what="cannot_measure_r"))
        return
    plan = tp.plan_quantities(trade.quantity, cfg, prices, step=step, min_qty=min_qty, min_notional=min_notional)
    floor_price = tp.breakeven_level(trade.side, trade.entry_price, buffer)
    for i, (lv, target, pl) in enumerate(zip(cfg.levels, prices, plan), start=1):
        reached, late = tp.level_reached(trade.side, price=price, peak=trade.peak_price, target=target, floor_price=floor_price)
        if not reached:
            break
        if not protection_guard.should_alert(account_id, "-", f"observe:{_tid(trade)}:{i}", now=now, repeat_hours=24.0):
            continue
        stop = tp.stop_level(trade.side, lv.stop_action, index=i, targets=[p for p in prices], entry=trade.entry_price, buffer=buffer, peak=trade.peak_price, atr=atr, r=r, cfg=cfg)
        what = "would_close_rest" if i == len(cfg.levels) else ("would_merge" if pl.state == "merged" else ("would_protect_only" if pl.qty <= 0 else "would_close"))
        logger.info(tp.journal_line(mode="observe", kind=kind, trade=_tid(trade), level=i, what=what, qty=pl.qty, target=target, price=price, late=late, stop_action=lv.stop_action,
                                    stop_to=("none" if stop is None else stop)))


# --- LIVE and DEMO ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


async def manage_live(ctx: "lifecycle.LiveContext", trade: Trade, *, price: float, atr: float | None, now_ms: int, cost_buffer: Callable[[], Awaitable[float]]) -> None:
    """One round for one LIVE or DEMO trade. Safe to call every round on every such trade: with the mode off, or the trade not open and protected, it returns at once. Never raises.
    A trade that owns an exchange-held target (exchange_target.py) is not managed here: that target closes the whole position and a polled level would race it."""
    if getattr(trade, "target_price", None) is not None:
        return
    try:
        await _manage_live(ctx, trade, price=price, atr=atr, now_ms=now_ms, cost_buffer=cost_buffer)
    except Exception as exc:  # noqa: BLE001 - the layer must never stop trade management
        try:
            logger.warning("take_profit: round failed for trade %s (%s)", _tid(trade), type(exc).__name__)
            if not ctx.session.is_active:
                ctx.session.rollback()
        except Exception:  # noqa: BLE001
            pass


async def _manage_live(ctx, trade, *, price, atr, now_ms, cost_buffer) -> None:
    s = ctx.settings
    kind = tp.kind_of(is_paper=bool(trade.is_paper), is_demo=bool(getattr(ctx, "is_demo", False) or trade.is_demo))
    decision = tp.mode_for(s.take_profit_mode, s.take_profit_live_enabled, kind)
    if decision == tp.DO_NOTHING or trade.is_paper:
        return
    account_id = lifecycle._safe_account_id(ctx)
    if ctx.venue.market_type != "futures":
        if protection_guard.should_alert(account_id, "-", f"observe:{_tid(trade)}:spot", now=ctx.now, repeat_hours=24.0):
            logger.info(tp.journal_line(mode=s.take_profit_mode, kind=kind, trade=_tid(trade), level=0, what="spot_excluded"))
        return
    if trade.status != TRADE_OPEN or trade.protection_status != PROTECTION_PROTECTED or not price > 0:
        return
    cfg = resolve_config(ctx.session, account_id, s)
    if cfg is None:
        return
    try:
        rules = ctx.venue._require_ready()
        step, min_qty, min_notional = rules.market_step, max(rules.market_min_qty, rules.min_qty), rules.min_notional
    except Exception:  # noqa: BLE001
        step, min_qty, min_notional = 0.0, 0.0, None
    if decision == tp.DO_OBSERVE:
        # reached only matters when the best price is near a target: skip the fee-tier read until the first level could be reached
        r = tp.risk_distance(trade.entry_price, trade.initial_stop_price)
        first = tp.target_price(trade.side, trade.entry_price, r, cfg, cfg.levels[0]) if cfg.levels else None
        best = advance_peak(trade.side, trade.peak_price, price)
        if first is None or is_better(trade.side, first, best):
            return
        buffer = await cost_buffer()
        _observe(trade, cfg, kind=kind, price=price, now=ctx.now, step=step, min_qty=min_qty, min_notional=min_notional, buffer=buffer, atr=atr, account_id=account_id)
        return
    # --- execute
    if not tables_ready(ctx.session):
        if protection_guard.should_alert(account_id, "-", "tp_tables_missing", now=ctx.now, repeat_hours=6.0):
            logger.warning("take_profit: mode %s but the migration c5e8a2f4b7d1 has not been run; doing nothing", s.take_profit_mode)
        return
    rows = _ensure_rows(ctx.session, trade, cfg, step=step, min_qty=min_qty, min_notional=min_notional, now=ctx.now)
    if rows is None:
        if protection_guard.should_alert(account_id, "-", f"tp_no_r:{_tid(trade)}", now=ctx.now, repeat_hours=24.0):
            logger.info(tp.journal_line(mode=s.take_profit_mode, kind=kind, trade=_tid(trade), level=0, what="cannot_measure_r"))
        return
    if all(r.state in TP_TERMINAL and r.stop_state != "pending" for r in rows):
        return
    r_dist = tp.risk_distance(trade.entry_price, trade.initial_stop_price)
    targets = [r.target_price for r in rows]
    buffer_cache: list[float] = []

    async def buffer() -> float:
        if not buffer_cache:
            buffer_cache.append(await cost_buffer())
        return buffer_cache[0]

    for row in rows:
        if trade.status != TRADE_OPEN:
            break  # another exit won this round: stand down
        reached, late = tp.level_reached(trade.side, price=price, peak=trade.peak_price, target=row.target_price, floor_price=float("inf") if trade.side == "long" else 0.0)
        if not reached and row.state in (TP_PENDING, TP_SENT) and trade.peak_price is not None and not is_better(trade.side, row.target_price, trade.peak_price):
            # only the best price reached the target (a spike between two rounds): the cost buffer decides whether a close now is still a net gain
            reached, late = tp.level_reached(trade.side, price=price, peak=trade.peak_price, target=row.target_price, floor_price=tp.breakeven_level(trade.side, trade.entry_price, await buffer()))
        if not reached:
            break
        if row.state in (TP_PENDING, TP_SENT):
            if late:
                row.late = True
            go_on = await _live_level(ctx, trade, row, rows, cfg, price=price, step=step, min_qty=min_qty, min_notional=min_notional, account_id=account_id, kind=kind)
            if not go_on:
                break
        if trade.status == TRADE_OPEN and row.state in TP_TERMINAL and row.stop_state == "pending":
            await _live_stop_action(ctx, trade, row, rows, cfg, price=price, atr=atr, r=r_dist, targets=targets, buffer=await buffer(), account_id=account_id, kind=kind)
    if trade.status == TRADE_OPEN and _trail_active(rows):
        await _live_trail(ctx, trade, cfg, price=price, atr=atr, r=r_dist, now_ms=now_ms, kind=kind)


def _trail_active(rows: list[TradeTpLevel]) -> bool:
    """A level whose stop action is `trail` has been reached (its row is final and the trade was not closed under it): the stop is ratcheted every round from then on."""
    return any(r.stop_action == tp.STOP_TRAIL and r.state in TP_TERMINAL and r.reason != "trade_closed" for r in rows)


async def _live_trail(ctx, trade, cfg, *, price, atr, r, now_ms, kind) -> None:
    """The continuing trail: best price minus max(trail_atr x ATR, trail_floor_r x R), favourable direction only, through move_stop. A move must improve the stop by PROFIT_MOVE_MIN_IMPROVE_ATR x ATR and at
    least PROFIT_MOVE_MIN_INTERVAL_SECONDS must have passed since the last one, so the exchange calls stay bounded."""
    s = ctx.settings
    level = tp.stop_level(trade.side, tp.STOP_TRAIL, index=1, targets=[], entry=trade.entry_price, buffer=0.0, peak=trade.peak_price, atr=atr, r=r, cfg=cfg)
    if level is None:
        return
    long_side = trade.side == "long"
    gain = (level - trade.stop_loss_price) if long_side else (trade.stop_loss_price - level)
    need = s.profit_move_min_improve_atr * atr if atr and atr > 0 else (0.1 * r if r else 0.0)
    if not gain > max(need, 0.0) or not (level < price if long_side else level > price):
        return
    last = _TRAIL_MOVES.get(_tid(trade))
    if last is not None and now_ms - last < s.profit_move_min_interval_seconds * 1000:
        return
    if await lifecycle.move_stop(ctx, trade, new_stop=level, current_price=price, reason="take_profit") == "moved":
        _TRAIL_MOVES[_tid(trade)] = now_ms
        logger.info(tp.journal_line(mode=s.take_profit_mode, kind=kind, trade=_tid(trade), level=0, what="trail_moved", stop=level))


async def _position(ctx, trade: Trade) -> float | None:
    """The exchange-confirmed position size (positive) in the trade's direction; None when it cannot be read or does not match the trade (the round is then skipped, never read as flat)."""
    try:
        signed = await ctx.venue.signed_position()
    except Exception:  # noqa: BLE001
        return None
    if signed == 0:
        return None
    if (signed > 0) != (trade.side == "long"):
        return None
    return abs(signed)


def _alert_once(ctx, account_id: str, key: str, text: str):
    if protection_guard.should_alert(account_id, "-", key, now=ctx.now, repeat_hours=6.0):
        return lifecycle._notify(ctx, text)
    return None


async def _live_level(ctx, trade, row, rows, cfg, *, price, step, min_qty, min_notional, account_id, kind) -> bool:
    """Work one level that has been reached. True: the level is done for this round and the next may be looked at; False: stop for this round."""
    s = ctx.settings
    session = ctx.session
    pair = lifecycle._pair(ctx, trade)
    is_last = row.level == len(rows)
    tag = f"[{lifecycle._mode_tag(ctx)}]"
    venue = ctx.venue
    # 1. an order already sent: read it back before anything else
    if row.state == TP_SENT:
        try:
            order = await venue.find_order(lifecycle.tp_client_id(trade, row.level, row.attempts or 0))
        except Exception:  # noqa: BLE001
            return False
        if order is None:
            pos = await _position(ctx, trade)
            if pos is None:
                return False
            if abs(pos - _expected_remaining(trade, rows)) <= max(step, 1e-12):
                row.state, row.reason, row.attempts, row.updated_at = TP_PENDING, "not_found_resend", (row.attempts or 0) + 1, ctx.now  # never placed: a fresh id on the next attempt
                session.commit()
            return False
        if not order.is_terminal:
            return False
        if order.filled > 0:
            await _record_fill(ctx, trade, row, rows, order, qty_before=_expected_remaining(trade, rows))
            return True
        row.state, row.reason, row.attempts, row.updated_at = TP_PENDING, "no_fill", (row.attempts or 0) + 1, ctx.now
        session.commit()
        return False
    # 2. pending
    if _backed_off(row, ctx.now):
        return False
    if not is_last and row.planned_qty <= 0:
        row.state, row.reason = TP_SKIPPED, "protect_only"
        session.commit()
        return True
    position = await _position(ctx, trade)
    if position is None:
        return False
    expected = _expected_remaining(trade, rows)
    if position > expected + max(step, 1e-12):
        if protection_guard.should_alert(account_id, "-", f"tp_bigger:{_tid(trade)}", now=ctx.now, repeat_hours=24.0):
            await lifecycle._notify(ctx, f"{tag} The position on {pair} is larger than the bot opened. The take-profit steps are paused for this trade; your stop-loss is unchanged.")
        row.reason = "position_larger_than_expected"
        session.commit()
        return False
    if position < expected - max(step, 1e-12):
        if protection_guard.should_alert(account_id, "-", f"tp_smaller:{_tid(trade)}", now=ctx.now, repeat_hours=24.0):
            logger.info(tp.journal_line(mode=s.take_profit_mode, kind=kind, trade=_tid(trade), level=row.level, what="position_reduced_by_hand", position=position, expected=expected))
        expected = position
    close_all = is_last
    reason_all = "last_level"
    q = 0.0
    if not is_last:
        q = tp.partial_quantity(planned=row.planned_qty, expected_remaining=expected, position=position, step=step)
        if q < max(min_qty, step) or (min_notional is not None and q * price < min_notional):
            nxt = _next_pending(rows, row.level)
            if nxt is not None:
                nxt.planned_qty += row.planned_qty
            row.state, row.reason = TP_MERGED, "below_minimum_at_execution"
            session.commit()
            return True
        if tp.remainder_too_small(position - q, price, min_qty=min_qty, min_notional=min_notional):
            close_all, reason_all = True, "remainder_below_minimum"
    if close_all:
        done_before = [r for r in rows if r.state == TP_FILLED]
        result = await lifecycle.execute_exit(ctx, trade, reason="take_profit", price_hint=price)
        if result == "closed":
            _record_full_close(session, trade, row, done_before, position, reason_all)
        return False
    # 3. the stop must fit the position that remains: a reduceOnly stop is replaced first; if that fails, no order is sent
    if trade.protective_kind == venue_mod.KIND_FUTURES_REDUCE:
        fit = await lifecycle.move_stop(ctx, trade, new_stop=trade.stop_loss_price, current_price=price, reason="take_profit", allow_same_level=True)
        if fit != "moved":
            row.reason = "stop_does_not_fit"
            session.commit()
            return False
    # 4. commit the intent BEFORE the order, then send
    attempt = row.attempts or 0
    row.state, row.client_order_id, row.reason = TP_SENT, lifecycle.tp_client_id(trade, row.level, attempt), None
    session.commit()
    outcome, order, detail = await lifecycle.tp_send_partial(ctx, trade, level=row.level, attempt=attempt, qty=q)
    if outcome == "filled":
        await _record_fill(ctx, trade, row, rows, order, qty_before=position)
        return True
    if outcome == "rejected":
        row.attempts = attempt + 1
        row.updated_at = ctx.now  # the back-off counts from here (explicit, so it does not depend on the database clock)
        row.state, row.reason = TP_PENDING, "rejected"
        if row.attempts >= MAX_ORDER_ATTEMPTS:
            row.state, row.reason = TP_FAILED, "rejected_3_times"
            nxt = _next_pending(rows, row.level)
            if nxt is not None:
                nxt.planned_qty += row.planned_qty
        session.commit()
        logger.warning("take_profit: level %d order refused for trade %s (%s); the existing stop stays; attempt %d", row.level, _tid(trade), detail, row.attempts)
        coro = _alert_once(ctx, account_id, f"tp_failed:{_tid(trade)}:{row.level}:{row.state}",
                           f"{tag} The take-profit step {row.level} on {pair} could not be placed. Your stop-loss is unchanged and the position stays protected. The bot tries again in a few minutes.")
        if coro is not None:
            await coro
        return row.state == TP_FAILED
    # 'open' or 'unknown': the row stays `sent`; the next round reads the order back before anything else
    row.reason = "unknown_outcome" if outcome == "unknown" else "order_open"
    session.commit()
    return False


async def _resolve_fill(ctx, trade, row, order) -> tuple[float, float | None, float | None, str | None, str]:
    """What the partial really filled, from the exchange and never from a stand-in: (quantity, price or None, commission in the quote currency or None, the asset of a commission the bot cannot value or None,
    where the price came from). Order of trust: the order response, then the order read back by its deterministic client id (average price and executed quantity), then the account's own fills of that order id
    (volume weighted price and commission). Binance can answer a market order with an average of 0 before the fill is reported, so a response without a positive price is never taken as a price. The entry price
    is never used in its place: if nothing carries a price the price is None."""
    venue = ctx.venue
    qty = order.filled
    price = order.average if (order.average and order.average > 0) else None
    fee = order.fee_quote
    source = "response" if price is not None else "unknown"
    fee_asset: str | None = None
    order_id = order.order_id
    if price is None or fee is None:
        cid = order.client_id or lifecycle.tp_client_id(trade, row.level, row.attempts or 0)
        try:
            again = await venue.find_order(cid)
        except Exception:  # noqa: BLE001 - a failed read-back falls through to the fills
            again = None
        if again is not None and again.filled > 0:
            order_id = again.order_id or order_id
            qty = again.filled
            if price is None and again.average and again.average > 0:
                price, source = again.average, "read_back"
            if fee is None and again.fee_quote is not None:
                fee = again.fee_quote
    if price is None or fee is None:
        try:
            since = int(lifecycle._aware(trade.opened_at).timestamp() * 1000) - 120_000 if trade.opened_at else 0
            fills = await venue.order_fills(order_id, since_ms=since)
        except Exception:  # noqa: BLE001
            fills = None
        if fills is not None and fills["qty"] >= qty * 0.999:
            if price is None and fills["price"] and fills["price"] > 0:
                price, source = fills["price"], "fills"
            if fee is None and fills["fee_quote"] is not None:
                fee = fills["fee_quote"]
            other = {a: v for a, v in (fills.get("other") or {}).items() if v > 0}
            if other:  # as paid (BNB); with a known fee beside it the commission was valued at the BNBUSDT price of the fill
                fee_asset = next(iter(other)) if len(other) == 1 else "MIXED"
            if fills.get("bnb_unvalued"):
                lifecycle._warn_bnb_unvalued(_tid(trade)[:8])
    return qty, price, fee, fee_asset, source


async def _record_fill(ctx, trade, row, rows, order, *, qty_before: float) -> None:
    session = ctx.session
    prev = [r for r in rows if r.state == TP_FILLED and r.funding_mark is not None]
    mark_prev = prev[-1].funding_mark if prev else 0.0
    qty, price, fee, fee_asset, source = await _resolve_fill(ctx, trade, row, order)
    funding_total = await lifecycle.read_funding(ctx, trade)
    funding, new_mark = tp.allocate_funding(funding_total, mark_prev, qty_before, qty)
    if price is not None:
        gross, net = tp.part_result(trade.side, trade.entry_price, price, qty, fee, funding)
    else:
        gross = net = None  # never a made-up zero: the part is filled, its price is unknown
    row.state = TP_FILLED
    row.reason = "fill_price_unknown" if price is None else (row.reason if row.reason in ("remainder_below_minimum", "last_level") else None)
    row.filled_qty, row.avg_price, row.order_id, row.fee_quote, row.funding_alloc, row.gross_pnl, row.net_pnl, row.funding_mark = qty, price, order.order_id or row.order_id, fee, funding, gross, net, new_mark
    row.fee_asset = fee_asset
    if row.stop_state == "none_needed" and trade.protective_kind == venue_mod.KIND_FUTURES_REDUCE:
        row.stop_state = "pending"  # a stop that does not shrink with the position is replaced after the partial
    session.commit()
    ctx.session.refresh(trade)
    pair = lifecycle._pair(ctx, trade)
    kind = tp.kind_of(is_paper=False, is_demo=bool(ctx.is_demo or trade.is_demo))
    logger.info(tp.journal_line(mode=ctx.settings.take_profit_mode, kind=kind, trade=_tid(trade), level=row.level, what="closed_part", qty=qty, price=("unknown" if price is None else price),
                                source=source, gross=("unknown" if gross is None else gross), net=("unknown" if net is None else net)))
    if price is None:
        # one owner alert per trade and level (a masked tail of the trade id, nothing else): the order filled, the price could not be read from the exchange
        if protection_guard.should_alert(lifecycle._safe_account_id(ctx), "-", f"tp_price_unknown:{_tid(trade)}:{row.level}", now=ctx.now, repeat_hours=24.0 * 365):
            from . import strategy_guards

            await strategy_guards.alert_owner(ctx.settings, f"Take profit {row.level} on trade ...{_tid(trade)[-4:]}: the partial close filled {qty:g} but its price could not be read from the exchange (order response, read-back and fills all empty). "
                                                           f"The row says 'fill_price_unknown' and its result is left empty; nothing was guessed. The rest of the position stays protected.")
        await lifecycle._notify(ctx, f"[{lifecycle._mode_tag(ctx)}] Take profit {row.level} on {pair}: closed {qty:g}. The fill price is being confirmed. The rest of the position stays protected by its stop.")
        return
    await lifecycle._notify(ctx, f"[{lifecycle._mode_tag(ctx)}] Take profit {row.level} on {pair}: closed {qty:g} at {price:.4f}. The rest of the position stays protected by its stop.")


def _record_full_close(session, trade, row, prev_filled, qty, reason) -> None:
    """The level closed everything that remained through lifecycle.execute_exit: the row takes the remainder of the trade's own gross result and funding, so the rows and the trade add up on those. The fee of this
    last part stays unknown in the row (the trade's fee columns are for reports only: no trading code reads them, tests/test_fee_capture.py); the report reads the trade's total fee and shows it beside the rows."""
    session.refresh(trade)
    gross_known = all(r.gross_pnl is not None for r in prev_filled)  # a part whose price is unknown makes the remainder's share unknown too: never a made-up zero
    gross_prev = sum(r.gross_pnl for r in prev_filled) if gross_known else 0.0
    mark = prev_filled[-1].funding_mark if prev_filled and prev_filled[-1].funding_mark is not None else 0.0
    funding = (trade.funding_quote - mark) if trade.funding_quote is not None else None
    gross = (trade.pnl - gross_prev) if (trade.pnl is not None and gross_known) else None
    row.state, row.reason, row.filled_qty = TP_FILLED, reason, qty
    row.avg_price = trade.exit_price
    row.gross_pnl, row.funding_alloc, row.funding_mark = gross, funding, trade.funding_quote
    row.fee_quote, row.net_pnl = None, None
    session.commit()


async def _live_stop_action(ctx, trade, row, rows, cfg, *, price, atr, r, targets, buffer, account_id, kind) -> None:
    session = ctx.session
    action = row.stop_action  # the STORED action of this level, never cfg.levels[row.level - 1]: the config may have changed since the rows were written (an open trade follows its stored rows)
    level = tp.stop_level(trade.side, action, index=row.level, targets=targets, entry=trade.entry_price, buffer=buffer, peak=trade.peak_price, atr=atr, r=r, cfg=cfg)
    long_side = trade.side == "long"
    target = trade.stop_loss_price
    if level is not None and (level > trade.stop_loss_price if long_side else level < trade.stop_loss_price):
        target = level
    needs_fit = trade.protective_kind == venue_mod.KIND_FUTURES_REDUCE and row.state == TP_FILLED and (row.filled_qty or 0.0) > 0 and row.reason != "last_level"
    if target == trade.stop_loss_price and not needs_fit:
        row.stop_state, row.stop_price = "none_needed", trade.stop_loss_price
        session.commit()
        return
    if not (target < price if long_side else target > price):
        row.stop_state = "none_needed"
        row.reason = row.reason or "price_through_level"
        session.commit()
        return
    result = await lifecycle.move_stop(ctx, trade, new_stop=target, current_price=price, reason="take_profit", allow_same_level=True)
    if result == "moved":
        row.stop_state, row.stop_price = "done", target
        session.commit()
        if action == tp.STOP_TRAIL:
            _TRAIL_MOVES[_tid(trade)] = int(ctx.now.timestamp() * 1000)
        logger.info(tp.journal_line(mode=ctx.settings.take_profit_mode, kind=kind, trade=_tid(trade), level=row.level, what="stop_moved", stop=target))
        await lifecycle._notify(ctx, f"[{lifecycle._mode_tag(ctx)}] Take profit {row.level} on {lifecycle._pair(ctx, trade)}: stop moved to {target:.4f}.")
    elif result == "skipped":
        row.stop_state = "none_needed"
        session.commit()
    # 'kept' (failed or backed off) and 'busy' leave the action pending: tried again after the back-off


# --- PAPER -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


async def manage_paper(session: Session, account, trade: Trade, settings: Settings, notifier, *, price: float, atr: float | None, now: datetime) -> None:
    """One round for one PAPER trade: the same levels, simulated at the price of the round (no fee: paper results are gross, as everywhere else in paper mode). Never raises."""
    try:
        await _manage_paper(session, account, trade, settings, notifier, price=price, atr=atr, now=now)
    except Exception as exc:  # noqa: BLE001
        try:
            logger.warning("take_profit: paper round failed for trade %s (%s)", _tid(trade), type(exc).__name__)
            if not session.is_active:
                session.rollback()
        except Exception:  # noqa: BLE001
            pass


async def _manage_paper(session, account, trade, settings, notifier, *, price, atr, now) -> None:
    decision = tp.mode_for(settings.take_profit_mode, settings.take_profit_live_enabled, tp.KIND_PAPER)
    if decision == tp.DO_NOTHING or not trade.is_paper or trade.status != TRADE_OPEN or not price > 0:
        return
    cfg = resolve_config(session, account.id, settings)
    if cfg is None:
        return
    buffer = assumed_cost_buffer(trade.entry_price, fee_bps_per_side=settings.fee_guard_fee_bps, slippage_bps_round_trip=settings.fee_guard_slippage_bps)
    if decision == tp.DO_OBSERVE:
        _observe(trade, cfg, kind=tp.KIND_PAPER, price=price, now=now, step=0.0, min_qty=0.0, min_notional=None, buffer=buffer, atr=atr, account_id=account.id)
        return
    if not tables_ready(session):
        return
    rows = _ensure_rows(session, trade, cfg, step=0.0, min_qty=0.0, min_notional=None, now=now)
    if rows is None:
        return
    r_dist = tp.risk_distance(trade.entry_price, trade.initial_stop_price)
    targets = [r.target_price for r in rows]
    for row in rows:
        if trade.status != TRADE_OPEN:
            break
        reached, late = tp.level_reached(trade.side, price=price, peak=trade.peak_price, target=row.target_price, floor_price=tp.breakeven_level(trade.side, trade.entry_price, buffer))
        if not reached:
            break
        if row.state == TP_PENDING:
            is_last = row.level == len(rows)
            row.late = bool(late)
            qty = trade.quantity
            if is_last or row.planned_qty >= qty:
                await _paper_close_all(session, account, trade, row, settings, notifier, price=price, now=now)
                return
            if row.planned_qty <= 0:
                row.state, row.reason = TP_SKIPPED, "protect_only"
                session.commit()
            else:
                part = row.planned_qty
                gross = (price - trade.entry_price) * part if trade.side == "long" else (trade.entry_price - price) * part
                row.state, row.filled_qty, row.avg_price, row.gross_pnl, row.net_pnl, row.fee_quote, row.funding_alloc = TP_FILLED, part, price, gross, gross, None, 0.0
                trade.quantity = qty - part
                account.paper_balance += gross
                session.commit()
                logger.info(tp.journal_line(mode=settings.take_profit_mode, kind=tp.KIND_PAPER, trade=_tid(trade), level=row.level, what="closed_part", qty=part, price=price, gross=gross))
                if account.notification_target is not None:
                    await notifier.send(account.notification_target, f"[PAPER] Take profit {row.level} on {trade.pair or account.pair}: closed {part:g} at {price:.4f}.")
        if row.state in TP_TERMINAL and row.stop_state == "pending":
            level = tp.stop_level(trade.side, row.stop_action, index=row.level, targets=targets, entry=trade.entry_price, buffer=buffer, peak=trade.peak_price, atr=atr, r=r_dist, cfg=cfg)  # the stored action of the level (see _live_stop_action)
            long_side = trade.side == "long"
            if level is not None and (level > trade.stop_loss_price if long_side else level < trade.stop_loss_price) and (level < price if long_side else level > price):
                trade.stop_loss_price = level
                row.stop_price = level
                row.stop_state = "done"
            else:
                row.stop_state = "none_needed"
            session.commit()
    if trade.status == TRADE_OPEN and _trail_active(rows):
        level = tp.stop_level(trade.side, tp.STOP_TRAIL, index=1, targets=[], entry=trade.entry_price, buffer=0.0, peak=trade.peak_price, atr=atr, r=r_dist, cfg=cfg)
        long_side = trade.side == "long"
        if level is not None and (level > trade.stop_loss_price if long_side else level < trade.stop_loss_price) and (level < price if long_side else level > price):
            trade.stop_loss_price = level
            session.commit()


async def _paper_close_all(session, account, trade, row, settings, notifier, *, price, now) -> None:
    qty = trade.quantity
    pnl_rest = (price - trade.entry_price) * qty if trade.side == "long" else (trade.entry_price - price) * qty
    earlier = sum((r.net_pnl or 0.0) for r in rows_of(session, _tid(trade)) if r.state == TP_FILLED)
    row.state, row.reason, row.filled_qty, row.avg_price, row.gross_pnl, row.net_pnl = TP_FILLED, "last_level", qty, price, pnl_rest, pnl_rest
    trade.exit_price = price
    trade.pnl = pnl_rest + earlier
    trade.status = "closed"
    trade.closed_at = now
    trade.close_reason = "take_profit"
    account.paper_balance += pnl_rest
    session.commit()
    close_rows(session, trade, settings)
    if account.notification_target is not None:
        await notifier.send(account.notification_target, f"[PAPER] Exited {trade.side.upper()} {trade.pair or account.pair} (take profit {row.level})")
