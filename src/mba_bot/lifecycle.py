"""The live-trade state machine: write-ahead entry, exchange-side
protection, idempotent exit, and reconciliation against Binance.

`trader.py` decides WHEN to enter or exit (signals, sizing, safety gates);
this module owns HOW a real position is opened, protected, monitored and
closed, and is the only place that moves a live `Trade` between states:

    pending ──entry filled──▶ protecting ──stop verified──▶ open
       │                          │                           │
       │ no fill                  │ cannot protect            │ exit / stop fired
       ▼                          ▼                           ▼
     void                 emergency close ──────────▶ closing ──▶ closed
                                  │ cannot verify flat         ▲
                                  ▼                            │
                              attention ───reconciled──────────┘

Invariants (each has tests in tests/test_protective_lifecycle.py):

* Intent is committed BEFORE any order is sent; an entry whose outcome is
  unknown is never re-sent, and blocks every other entry for the account
  (the partial unique index on trades enforces this in the database).
* Client order ids are a pure function of (trade id, role, attempt), so any
  retry looks up / duplicates nothing.
* Only `execute_exit` closes exposure, and it first claims the trade
  atomically (status -> closing), cancels and confirms the protective stop,
  then re-reads exchange truth and closes only what is actually left.
* Futures exits are reduce-only; Spot never sells more than the bot's
  remaining quantity or the free balance.
* A live trade is only "open" once its protective stop has been placed AND
  read back from Binance.
* Nothing here swallows an unknown: when exchange state cannot be read the
  trade stays where it is and the next reconciliation tries again.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import ccxt.async_support as ccxt_async
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import kill_switch, pnl_labels, protection_guard, take_profit
from . import venue as venue_mod
from .config import Settings
from .multi_trade import EMA_STRATEGY_ID
from .models import (
    NON_TERMINAL_TRADE_STATUSES,
    PROTECTION_CANCELLED,
    PROTECTION_MISSING,
    PROTECTION_PENDING,
    PROTECTION_PROTECTED,
    PROTECTION_TRIGGERED,
    TRADE_ATTENTION,
    TRADE_CLOSED,
    TRADE_CLOSING,
    TRADE_OPEN,
    TRADE_PENDING,
    TRADE_PROTECTING,
    TRADE_VOID,
    Trade,
    TradingAccount,
)
from .notifications import Notifier
from .venue import (
    CLIENT_ID_PREFIX,
    KIND_SPOT_LIMIT,
    ProtectionOrder,
    ProtectionUnavailable,
    Venue,
)

logger = logging.getLogger(__name__)

_sleep = venue_mod._sleep  # re-bound by tests via monkeypatch of this module attribute

MAX_EXIT_ATTEMPTS = 5

# Attention reasons (stored on Trade.attention_reason, never shown raw).
ATTN_UNPROTECTED = "unprotected_position"
ATTN_ENTRY_UNRESOLVED = "entry_unresolved"
ATTN_ORPHAN_POSITION = "orphan_position"
ATTN_SIDE_MISMATCH = "position_side_mismatch"
ATTN_EXIT_FAILED = "exit_failed"
ATTN_RESIDUAL = "residual_exposure"
ATTN_CANNOT_VERIFY = "cannot_verify_exchange"
ATTN_CANNOT_CANCEL = "cannot_cancel_protection"


class EntryRefused(RuntimeError):
    """A pre-entry safety check failed; no order was placed. `.message` is
    customer-safe."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class LiveContext:
    session: Session
    account: TradingAccount
    venue: Venue
    settings: Settings
    notifier: Notifier
    now: datetime
    # Set by establish_protection when it gives up: "structural" | "transient" | "other" (see classify_protection_failure)
    protection_failure_kind: str | None = None
    protection_failure_detail: str | None = None
    slot_cap: int = 1  # how many non-terminal trades a live account may hold (live_multi.slot_cap; 1 unless LIVE_MULTI_POSITION is on)
    is_demo: bool = False  # DEMO mode: the trade is recorded as a demo trade and every message says DEMO, never LIVE


# --- ids / small helpers --------------------------------------------------------


def _mode_tag(ctx) -> str:
    return "DEMO" if getattr(ctx, "is_demo", False) else "LIVE"


def client_id(trade: Trade, role: str, attempt: int = 0) -> str:
    """Deterministic Binance client order id (<= 36 chars, [A-Za-z0-9]):
    entry `mba<24 hex>e`, stop `...s<n>`, exit `...x<n>`."""
    base = CLIENT_ID_PREFIX + trade.id.replace("-", "")[:24]
    if role == "entry":
        return base + "e"
    if role == "stop":
        return f"{base}s{attempt}"
    if role == "exit":
        return f"{base}x{attempt}"
    if role == "target":  # the exchange-held take-profit (exchange_target.py): `...g<seq>`, a cancelled id is never reused
        return f"{base}g{attempt}"
    raise ValueError(role)


def tp_client_id(trade: Trade, level: int, attempt: int = 0) -> str:
    """Deterministic client order id of a take-profit level's partial close (docs/safety/take_profit_management.md): `mba<24 hex>t<level><attempt>`, a pure function of (trade, level, attempt), 30 characters."""
    if not (1 <= level <= 9 and 0 <= attempt <= 9):
        raise ValueError("level and attempt must each be one digit")
    return f"{CLIENT_ID_PREFIX}{trade.id.replace('-', '')[:24]}t{level}{attempt}"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pair(ctx: LiveContext, trade: Trade) -> str:
    return trade.pair or ctx.account.pair


_DEFINITIVE_REJECTIONS = tuple(
    getattr(ccxt_async, name)
    for name in (
        "InsufficientFunds",
        "InvalidOrder",
        "BadRequest",
        "PermissionDenied",
        "AuthenticationError",
        "AccountSuspended",
        "NotSupported",
    )
    if hasattr(ccxt_async, name)
)


def is_definitive_rejection(exc: BaseException) -> bool:
    """True for errors where Binance clearly refused the request (nothing
    was created). Everything else - timeouts, 5xx, a generic ExchangeError,
    or a non-ccxt exception - leaves the outcome UNKNOWN."""
    if isinstance(exc, ccxt_async.NetworkError):
        return False
    return isinstance(exc, _DEFINITIVE_REJECTIONS)


def _cas(session: Session, trade: Trade, expected: tuple[str, ...], new: str, **fields) -> bool:
    """Atomic compare-and-set on trade.status. Returns False (and refreshes
    `trade`) if another worker already moved it. Commits - this IS the
    durable checkpoint."""
    try:
        result = session.execute(
            update(Trade).where(Trade.id == trade.id, Trade.status.in_(expected)).values(status=new, **fields)
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    session.refresh(trade)
    return result.rowcount == 1


def _set(session: Session, trade: Trade, **fields) -> None:
    """Unconditional field update + commit (for non-status fields)."""
    for key, value in fields.items():
        setattr(trade, key, value)
    try:
        session.commit()
    except Exception:
        session.rollback()
        raise


async def _notify(ctx: LiveContext, message: str) -> None:
    account_id = _safe_account_id(ctx)
    try:
        target = ctx.account.notification_target
        if target is None:
            return
        await ctx.notifier.send(target, message)
    except Exception:  # noqa: BLE001 - a message that cannot be sent (or a target that cannot be read) never stops what follows
        _safe_log("exception", "account %s: failed to send a safety notification", account_id)


def _pnl(side: str, entry: float, exit_: float, qty: float) -> float:
    return (exit_ - entry) * qty if side == "long" else (entry - exit_) * qty


# --- entry --------------------------------------------------------------------------


async def preflight_entry(ctx: LiveContext) -> None:
    """Read-only checks that must pass before a live entry is even
    recorded. Raises EntryRefused (customer-safe message) or lets a
    network error propagate (fail closed: no entry this cycle).

    * Futures: the contract must be FLAT. A pre-existing position (the
      customer's own, or one this database lost track of) would be covered
      by a closePosition stop and could be stacked on by the entry.
    * No bot-prefixed order may be resting: a stale conditional left over
      from an earlier trade could later close a NEW position.
    """
    venue = ctx.venue
    if venue.market_type == "futures":
        position = await venue.signed_position()  # type: ignore[attr-defined]
        if abs(position) > 0:
            raise EntryRefused(
                "There is already an open position on this pair in your Binance Futures account that the bot "
                "did not open, so no new trade was started."
            )
    stale = [(cid, cond) for cid, cond in await venue.list_open_bot_orders()]
    for cid, cond in stale:
        logger.warning("account %s: cancelling stale bot order before entry", ctx.account.id)
        await venue.cancel_by_client_id(cid, conditional=cond)
    if stale:
        remaining = await venue.list_open_bot_orders()
        if remaining:
            raise EntryRefused("A leftover order from an earlier trade could not be cleared, so no new trade was started.")


async def open_live_trade(
    ctx: LiveContext,
    *,
    side: str,
    quantity: float,
    signal_price: float,
    stop_price: float,
    risk_text: str,
    strategy_id: str = EMA_STRATEGY_ID,
    pair: str | None = None,
) -> Trade | None:
    """Write-ahead -> entry order -> resolve fill -> protect -> open.
    Returns the Trade (any state) or None if the write-ahead insert lost to
    another non-terminal trade (the database invariant)."""
    session, account, venue = ctx.session, ctx.account, ctx.venue
    if not venue.entries_allowed:
        raise venue_mod.EntryForbidden("open_live_trade requires an entry-capable venue")
    # Last line of defence for the operator kill switch: BEFORE the write-ahead row and before any order. The trader
    # stops an entry earlier; this makes the guarantee hold for any other caller. Protection and exits are not gated.
    paused = await kill_switch.acheck(session, ctx.settings)
    if paused.engaged:
        raise kill_switch.EntryPaused(paused)
    from . import exchange_target

    if exchange_target.signal_already_used(session, ctx.settings, account_id=account.id, pair=pair or account.pair, strategy_id=strategy_id, now=ctx.now):
        logger.info("account %s: not entering %s: the last trade on this pair and strategy was closed by its take-profit and no new candle has opened (a fresh signal is required)", account.id, pair or account.pair)
        return None
    stop = venue.round_stop(stop_price, side=side)
    # A LIVE account holds at most ONE non-terminal trade unless LIVE_MULTI_POSITION is on and the account has more slots (live_multi.slot_cap, never above 3). The database allows one per account AND
    # pair, so this is the check that keeps the slot rule: before any write and before any order.
    held = session.execute(select(Trade.id, Trade.live_slot).where(Trade.account_id == account.id, Trade.status.in_(NON_TERMINAL_TRADE_STATUSES))).all()
    cap = max(1, min(3, ctx.slot_cap))
    if len(held) >= cap:
        logger.warning("account %s: %d non-terminal trade(s) already exist, the account holds at most %d; not entering", account.id, len(held), ctx.slot_cap)
        return None
    taken_slots = {row[1] if row[1] is not None else 0 for row in held}
    slot = next((n for n in range(cap) if n not in taken_slots), None)
    if slot is None:
        return None
    trade = Trade(
        account_id=account.id,
        side=side,
        is_paper=False,
        is_demo=ctx.is_demo,
        strategy_id=strategy_id,
        entry_price=signal_price,
        quantity=quantity,
        stop_loss_price=stop,
        initial_stop_price=stop,
        live_slot=slot,
        status=TRADE_PENDING,
        opened_at=ctx.now,
        pair=pair or account.pair,
        protection_status=PROTECTION_PENDING,
        protection_attempt=0,
        exit_attempt=0,
    )
    session.add(trade)
    try:
        session.commit()  # WRITE-AHEAD: the intent exists durably before any order does.
    except IntegrityError:
        session.rollback()
        logger.warning("account %s: a non-terminal trade already exists, not entering", account.id)
        return None
    except Exception:
        session.rollback()
        raise

    cid = client_id(trade, "entry")
    try:
        order = await venue.place_entry(side, quantity, cid)
    except Exception as exc:
        return await _resolve_entry_submission_error(ctx, trade, exc, risk_text=risk_text)
    return await _after_entry(ctx, trade, order, risk_text=risk_text)


async def _resolve_entry_submission_error(ctx: LiveContext, trade: Trade, exc: BaseException, *, risk_text: str) -> Trade:
    account_id = _safe_account_id(ctx)
    cid = client_id(trade, "entry")
    _safe_log("warning", "account %s: entry submission raised %s; checking Binance for the order", account_id, type(exc).__name__)
    try:
        found = await ctx.venue.find_order(cid)
    except Exception:
        # Cannot tell whether it exists. NEVER re-send; leave it pending for the reconciler.
        _safe_log("warning", "account %s: entry outcome unknown, leaving trade pending", account_id)
        return trade
    if found is not None:
        return await _after_entry(ctx, trade, found, risk_text=risk_text)
    if is_definitive_rejection(exc):
        _cas(ctx.session, trade, (TRADE_PENDING,), TRADE_VOID, closed_at=ctx.now, close_reason="entry_rejected")
        raise exc
    # Timed out / unreadable and Binance has no record YET: it may still be
    # in flight. Leave it pending; reconcile_trade voids it only once it is
    # old enough that it cannot still arrive.
    return trade


ENTRY_FILL_READS = 2  # the fills of the entry order are read once and, when they are not visible yet, once more after a short pause
ENTRY_FILL_PAUSE_SECONDS = 0.5


@dataclass(frozen=True)
class EntryFill:
    price: float
    source: str  # "fills" | "response" | "signal"
    fee_quote: float | None
    fee_asset: str | None = None
    fee_asset_amount: float | None = None


async def _entry_fill(ctx: LiveContext, trade: Trade, order: venue_mod.OrderInfo, *, signal_price: float | None = None) -> EntryFill:
    """The price this entry really filled at, and its commission, from the exchange. Order of preference: (1) the account's own fills of the entry order, volume weighted (they must cover the filled quantity;
    when they are not visible yet the read is repeated once after ENTRY_FILL_PAUSE_SECONDS); (2) the average price on the order response or its read-back; (3) the SIGNAL price the trade row was created with,
    which is never hidden: one journal warning names the trade (first 8 characters). Never raises and never blocks the protective stop beyond those two reads: a failed read is a missing read. The commission is
    taken from the same fills (`entry_fee_quote` when every commission is convertible; otherwise the response's, or none, and `fee_asset` names an asset the bot does not value, as paid, as in docs/safety/net_pnl.md)."""
    tid = str(_safe_get(trade, "id", "?"))[:8]
    signal = signal_price if signal_price is not None else _safe_get(trade, "entry_price", None)  # the trade row holds the signal price only until the first record of the entry
    fills = None
    if order.order_id is not None:
        try:
            since = int(_aware(trade.opened_at).timestamp() * 1000) - 120_000 if trade.opened_at else 0
        except Exception:  # noqa: BLE001
            since = 0
        for n in range(ENTRY_FILL_READS):
            try:
                got = await ctx.venue.order_fills(order.order_id, since_ms=since)
            except Exception as exc:  # noqa: BLE001 - a failed read is a missing read
                _safe_log("warning", "trade %s: the entry fills could not be read (%s)", tid, type(exc).__name__)
                got = None
            if got is not None and order.filled - got["qty"] <= order.filled / 1000 and got["price"] > 0:
                fills = got
                break
            if n + 1 < ENTRY_FILL_READS:
                await _sleep(ENTRY_FILL_PAUSE_SECONDS)
    if fills is not None:
        fee_quote = fills["fee_quote"] if fills["fee_quote"] is not None else order.fee_quote
        other = {a: v for a, v in (fills.get("other") or {}).items() if v > 0}
        asset = amount = None
        if other:  # the commission as paid (BNB), whether or not it could be valued: a known fee_quote beside a fee_asset is a BNB commission valued at the BNBUSDT price of the fill
            asset = next(iter(other)) if len(other) == 1 else "MIXED"
            amount = sum(other.values()) if len(other) == 1 else None
        if fills.get("bnb_unvalued"):
            _warn_bnb_unvalued(tid)
        fill = EntryFill(fills["price"], "fills", fee_quote, asset, amount)
    elif order.average and order.average > 0:
        fill = EntryFill(order.average, "response", order.fee_quote)
        _safe_log("warning", "trade %s: the entry fills were not available; the entry price is the order's average", tid)
    else:
        fill = EntryFill(signal, "signal", order.fee_quote)
        _safe_log("warning", "trade %s: the entry price is the SIGNAL price: neither the exchange's fills nor the order's average were available", tid)
    _safe_log("info", "trade %s: entry price %s source=%s signal=%s", tid, fill.price, fill.source, signal)
    return fill


async def _after_entry(ctx: LiveContext, trade: Trade, order: venue_mod.OrderInfo, *, risk_text: str = "") -> Trade:
    venue, session = ctx.venue, ctx.session
    cid = client_id(trade, "entry")
    if not order.is_terminal or (order.status == "closed" and order.filled <= 0):
        resolved = await venue.await_final(
            cid, attempts=ctx.settings.entry_resolve_attempts, delay=ctx.settings.entry_resolve_delay_seconds
        )
        if resolved is not None:
            order = resolved
    if not order.is_terminal:
        logger.warning("account %s: entry order not yet terminal, leaving trade pending", ctx.account.id)
        return trade  # market orders should not rest; the reconciler keeps polling
    if order.filled <= 0:
        _cas(session, trade, (TRADE_PENDING, TRADE_ATTENTION), TRADE_VOID, closed_at=ctx.now, close_reason="entry_not_filled", entry_order_id=order.order_id)
        return trade

    # Quantity the bot holds from this fill. Futures: the filled size. Spot:
    # filled minus the base-asset commission, but ONLY from exchange-confirmed
    # data. If the order response carried no commission information the net
    # quantity is not yet known: record the gross fill with entry_fee_base
    # unset, and _protect_or_emergency resolves it from the fill records (or
    # takes the emergency path) before any stop is sized. Nothing is assumed.
    held = order.filled
    fee_base: float | None = None
    if venue.market_type == "spot" and order.fee_known:
        fee_base = order.fee_base
        held = venue.net_from_fee(order.filled, fee_base)  # type: ignore[attr-defined]
    # What is recorded NOW is provisional and costs no extra exchange call: the response's average (or the signal price) and the response's commission. The protective stop is placed next, with no read of the trade history
    # in front of it (docs/safety/fee_capture.md). The entry price is then replaced by the volume weighted price of the exchange's own fills of this order (`_record_entry_fill`), still in this cycle.
    signal_price = trade.entry_price  # the trade row holds the SIGNAL price until this record
    entry_price = order.average if order.average and order.average > 0 else signal_price
    moved = _cas(
        session,
        trade,
        (TRADE_PENDING, TRADE_ATTENTION),
        TRADE_PROTECTING,
        entry_order_id=order.order_id,
        entry_price=entry_price,
        quantity=held,
        entry_fee_base=fee_base,
        entry_fee_quote=order.fee_quote,
        attention_reason=None,
    )
    if not moved and trade.status not in (TRADE_PROTECTING, TRADE_OPEN):
        return trade
    if trade.status == TRADE_OPEN:
        return trade
    trade = await _protect_or_emergency(ctx, trade, risk_text=risk_text, announce_entry=False)
    if trade.status == TRADE_OPEN and trade.protection_status == PROTECTION_PROTECTED:
        await _record_entry_fill(ctx, trade, order, signal_price=signal_price)  # after the stop rests, before the customer is told the entry price
        await _announce_entry(ctx, trade, risk_text)
        try:  # the exchange-held target (OFF by default): planned and placed only now that the stop is confirmed; a failure here never touches the trade
            from . import exchange_target

            await exchange_target.on_protected(ctx, trade)
        except Exception as exc:  # noqa: BLE001
            _safe_log("warning", "account %s: the exchange take-profit step failed (%s); the stop is unchanged", _safe_account_id(ctx), type(exc).__name__)
    return trade


async def _announce_entry(ctx: LiveContext, trade: Trade, risk_text: str) -> None:
    await _notify(
        ctx,
        f"[{_mode_tag(ctx)}] Entered {trade.side.upper()} {_pair(ctx, trade)}\n"
        f"Entry: {trade.entry_price:.4f}  Qty: {trade.quantity:.6f}  Stop: {trade.stop_loss_price:.4f} "
        f"(resting at Binance)\n{risk_text}".rstrip() + (f"\nStrategy: {trade.strategy_id}" if trade.strategy_id and trade.strategy_id != EMA_STRATEGY_ID else ""),
    )


_ENTRY_CORRECTED: set[str] = set()  # trades whose entry price was read back from the exchange's fills in this process (so the close does not read it again); a restart empties it, and a close then reads it once


async def _record_entry_fill(ctx: LiveContext, trade: Trade, order: venue_mod.OrderInfo, *, signal_price: float | None = None) -> None:
    """Replace the provisional entry price by the exchange's own (see `_entry_fill`) and record the commission from the same fills. No resting stop is touched: `stop_loss_price` and `initial_stop_price` keep
    the prices that rest at Binance, so R (the entry's distance to the initial stop) becomes the distance really taken. Never raises into the trade lifecycle."""
    try:
        fill = await _entry_fill(ctx, trade, order, signal_price=signal_price)
        fields: dict = {"entry_price": fill.price}
        if fill.fee_quote is not None:
            fields["entry_fee_quote"] = fill.fee_quote
        if fill.fee_asset:
            fields.update(fee_asset=fill.fee_asset, fee_asset_amount=fill.fee_asset_amount)
        if _cas(ctx.session, trade, (TRADE_OPEN,), TRADE_OPEN, **fields):
            _remember_corrected(trade)
    except Exception as exc:  # noqa: BLE001 - a record of what the entry cost must never stop trade management
        _safe_log("warning", "trade %s: the entry price could not be recorded from the fills (%s)", str(_safe_get(trade, "id", "?"))[:8], type(exc).__name__)


async def _entry_fill_for_close(ctx: LiveContext, trade: Trade) -> EntryFill | None:
    """At the close: the entry price from the exchange's fills when this process has not recorded it from them yet. Only the fills count here (the response and the signal price are what the row already holds)."""
    tid = str(_safe_get(trade, "id", "?"))
    order_id = _safe_get(trade, "entry_order_id", None)
    if tid in _ENTRY_CORRECTED or not order_id:
        return None
    try:
        from types import SimpleNamespace

        fill = await _entry_fill(ctx, trade, SimpleNamespace(order_id=order_id, filled=_safe_get(trade, "quantity", 0.0) or 0.0, average=None, fee_quote=None))
    except Exception:  # noqa: BLE001
        return None
    if fill.source != "fills":
        return None
    _remember_corrected(trade)
    return fill


def _remember_corrected(trade: Trade) -> None:
    if len(_ENTRY_CORRECTED) > 2000:
        _ENTRY_CORRECTED.clear()
    _ENTRY_CORRECTED.add(str(_safe_get(trade, "id", "?")))


# --- protection ---------------------------------------------------------------------


def _is_transient(exc: BaseException) -> bool:
    return not is_definitive_rejection(exc)


# Why a protective stop could not be established. Only STRUCTURAL failures feed the repeat-failure limit
# (protection_guard): they repeat identically until something about the account or contract changes. TRANSIENT ones
# are exchange/API trouble and say nothing about this pair; OTHER is anything we cannot classify.
PROTECTION_STRUCTURAL = "structural"
PROTECTION_TRANSIENT = "transient"
PROTECTION_OTHER = "other"

# The close_reason strings live in protection_guard (which counts them); imported here so there is one source.
from .protection_guard import EMERGENCY_REASON_OTHER, EMERGENCY_REASON_STRUCTURAL, EMERGENCY_REASON_TRANSIENT  # noqa: E402

_STRUCTURAL_REJECTIONS = tuple(
    getattr(ccxt_async, name) for name in ("InvalidOrder", "BadRequest", "NotSupported") if hasattr(ccxt_async, name)
)


def classify_protection_failure(exc: BaseException) -> str:
    if isinstance(exc, ProtectionUnavailable):
        return PROTECTION_STRUCTURAL
    if isinstance(exc, ccxt_async.NetworkError):  # includes timeouts, 5xx/unavailable, rate limits
        return PROTECTION_TRANSIENT
    if isinstance(exc, _STRUCTURAL_REJECTIONS):
        return PROTECTION_STRUCTURAL
    return PROTECTION_OTHER


async def _place_and_verify(ctx: LiveContext, trade: Trade) -> str:
    """One protection attempt. Returns 'protected' or 'executed' (the stop
    already fired). Raises on any failure."""
    venue, session = ctx.venue, ctx.session
    if not trade.protection_attempt:
        _set(session, trade, protection_attempt=1)
    cid = client_id(trade, "stop", trade.protection_attempt)

    existing = await venue.get_protection(kind=trade.protective_kind, client_id=cid)
    if existing is not None:
        if existing.is_resting:
            return _adopt_protection(ctx, trade, existing)
        if existing.state in ("filled", "triggered") or existing.filled > 0:
            return "executed"
        # Terminal with nothing executed: this attempt is burned; use a fresh id.
        _set(session, trade, protection_attempt=trade.protection_attempt + 1)
        cid = client_id(trade, "stop", trade.protection_attempt)

    # Bound the quantity by what the exchange confirms is available: never
    # more than the bot-attributable quantity, never more than the free
    # balance (the wallet may hold the customer's own units too, so free is
    # only an upper bound, never the amount to protect).
    protectable = await venue.protectable_quantity(trade.quantity)
    if protectable < trade.quantity:
        logger.warning("account %s: available balance below the expected quantity, protecting what is there", ctx.account.id)
        _set(session, trade, quantity=protectable)
    await venue.protection_precheck(side=trade.side, stop_price=trade.stop_loss_price)
    try:
        placed = await venue.place_protection(
            side=trade.side, quantity=trade.quantity, stop_price=trade.stop_loss_price, client_id=cid, entry_price=trade.entry_price
        )
    except Exception as exc:
        if is_definitive_rejection(exc) or isinstance(exc, ProtectionUnavailable):
            _set(session, trade, protection_attempt=trade.protection_attempt + 1)
        raise
    verified = await venue.get_protection(kind=placed.kind, client_id=cid)
    if verified is None:
        raise RuntimeError("protective order could not be read back")
    if verified.is_resting:
        # One INFO line each time a protective stop is placed and read back resting: the first placement, and a re-placement after reconcile found it missing (no key, secret or signature is ever in it).
        _safe_log("info", "trade %s: protective stop placed at %s (client id ...%s)", str(_safe_get(trade, "id", "?"))[:8], verified.stop_price if verified.stop_price is not None else trade.stop_loss_price, cid[-8:])
        return _adopt_protection(ctx, trade, verified)
    if verified.state in ("filled", "triggered") or verified.filled > 0:
        return "executed"
    raise RuntimeError("protective order is not resting after placement")


def _adopt_protection(ctx: LiveContext, trade: Trade, prot: ProtectionOrder) -> str:
    moved = _cas(
        ctx.session,
        trade,
        (TRADE_PROTECTING, TRADE_OPEN, TRADE_ATTENTION),
        TRADE_OPEN,
        protective_order_id=prot.order_id,
        protective_kind=prot.kind,
        protective_limit_price=prot.limit_price,
        protection_status=PROTECTION_PROTECTED,
        protection_verified_at=ctx.now,
        attention_reason=None,
    )
    if not moved:
        # Someone else moved the trade (e.g. an exit lease): this stop is
        # not ours to declare "protected".
        raise RuntimeError("trade changed state while verifying its protective order")
    return "protected"


async def establish_protection(ctx: LiveContext, trade: Trade) -> str:
    """Bounded attempts to get a verified resting stop. Returns
    'protected', 'executed', or 'failed'. Deterministic rejections stop
    retrying immediately."""
    attempts = max(1, ctx.settings.protection_max_attempts)
    account_id = _safe_account_id(ctx)  # read once, before any attempt can fail: the failure handler below reads nothing from the database
    for i in range(attempts):
        # Each attempt starts with no classification, so the one used for the emergency exit can only come from the
        # attempt that actually failed last (never from an earlier attempt, trade or call on this context).
        ctx.protection_failure_kind = None
        ctx.protection_failure_detail = None
        try:
            return await _place_and_verify(ctx, trade)
        except Exception as exc:
            # ProtectionUnavailable carries one of this codebase's own fixed reasons (never exchange text), so it is
            # safe to log and says which check refused; every other exception logs its type only, as before.
            kind = classify_protection_failure(exc)
            ctx.protection_failure_kind = kind
            ctx.protection_failure_detail = str(exc) if isinstance(exc, ProtectionUnavailable) and str(exc) else None
            _safe_log(
                "warning", "account %s: protective stop attempt %d/%d failed (%s%s) [%s]", account_id, i + 1, attempts,
                type(exc).__name__, f": {exc}" if isinstance(exc, ProtectionUnavailable) and str(exc) else "", kind,
            )
            # An InsufficientFunds from the exchange means the free balance moved
            # between our read and the order: retrying re-reads it and re-bounds
            # the quantity (the attempt id was already advanced).
            retryable = _is_transient(exc) or isinstance(exc, ccxt_async.InsufficientFunds)
            if not retryable or isinstance(exc, ProtectionUnavailable):
                break
            if i + 1 < attempts:
                await _sleep(ctx.settings.protection_retry_delay_seconds)
    return "failed"


async def _protect_or_emergency(
    ctx: LiveContext, trade: Trade, *, risk_text: str = "", announce_entry: bool = False, was_attention: bool = False
) -> Trade:
    if ctx.venue.market_type == "spot" and trade.entry_order_id and trade.entry_fee_base is None:
        if not await _resolve_spot_quantity(ctx, trade):
            return await emergency_close(
                ctx, trade, reason="quantity_unverifiable",
                why="Binance's fill details for this trade could not be confirmed, so no protective stop could be "
                "sized safely",
            )

    # Spot dust: a fill too small to place ANY stop on is also too small to
    # sell; there is nothing the exchange would let us do about it.
    if (
        ctx.venue.market_type == "spot"
        and not ctx.venue.can_protect(trade.quantity, trade.stop_loss_price)  # type: ignore[attr-defined]
        and not ctx.venue.can_sell(trade.quantity, trade.entry_price)  # type: ignore[attr-defined]
    ):
        _cas(
            ctx.session, trade, (TRADE_PROTECTING, TRADE_ATTENTION), TRADE_CLOSED,
            closed_at=ctx.now, close_reason="dust_unprotectable", exit_price=trade.entry_price, pnl=0.0,
            protection_status=PROTECTION_CANCELLED,
        )
        await _notify(ctx, f"[{_mode_tag(ctx)}] A tiny partial fill was below Binance's minimum tradable size, so no stop could be placed on it. No trade is open.")
        return trade

    outcome = await establish_protection(ctx, trade)
    if outcome == "protected":
        if was_attention:
            await _clear_attention(ctx, trade)
        if announce_entry:
            await _notify(
                ctx,
                f"[{_mode_tag(ctx)}] Entered {trade.side.upper()} {_pair(ctx, trade)}\n"
                f"Entry: {trade.entry_price:.4f}  Qty: {trade.quantity:.6f}  Stop: {trade.stop_loss_price:.4f} "
                f"(resting at Binance)\n{risk_text}".rstrip() + (f"\nStrategy: {trade.strategy_id}" if trade.strategy_id and trade.strategy_id != EMA_STRATEGY_ID else ""),
            )
        return trade
    if outcome == "executed":
        await finalize_exchange_close(ctx, trade, reason="exchange_stop_triggered")
        return trade
    kind = ctx.protection_failure_kind or PROTECTION_OTHER
    if kind == PROTECTION_STRUCTURAL:
        detail = f" ({ctx.protection_failure_detail})" if ctx.protection_failure_detail else ""
        return await emergency_close(
            ctx, trade, reason=EMERGENCY_REASON_STRUCTURAL,
            why=f"Binance cannot hold a protective stop for this trade{detail}",
        )
    if kind == PROTECTION_TRANSIENT:
        return await emergency_close(
            ctx, trade, reason=EMERGENCY_REASON_TRANSIENT,
            why="Binance could not be reached reliably enough to place the protective stop (a temporary connection "
            "or exchange problem, not a problem with your settings)",
        )
    return await emergency_close(
        ctx, trade, reason=EMERGENCY_REASON_OTHER, why="the protective stop could not be confirmed on Binance",
    )


async def _fee_from_fills(venue, trade: Trade, *, order_side: str, quantity: float) -> float | None:
    """The actual commission of a fill in the quote currency from the account's own trade records (docs/safety/fee_capture.md), or None. A read, wrapped so that a failed or odd answer can never
    change what the trade lifecycle does: the fee is recorded for reporting only. A commission paid in another asset (BNB) is added to `venue.fee_other_total` as paid (docs/safety/net_pnl.md)."""
    try:
        since = int(_aware(trade.opened_at).timestamp() * 1000) - 120_000 if trade.opened_at else 0
        venue.last_fee_other = {}
        fee = await venue.fills_fee_quote(order_side=order_side, since_ms=since, max_quantity=quantity)
        if getattr(venue, "last_bnb_unvalued", False):
            _warn_bnb_unvalued(str(_safe_get(trade, "id", "?"))[:8])
        total = getattr(venue, "fee_other_total", None)
        if isinstance(total, dict):
            for asset, amount in (venue.last_fee_other or {}).items():
                total[asset] = total.get(asset, 0.0) + amount
        return fee
    except Exception:  # noqa: BLE001
        return None


_BNB_WARNED: set[str] = set()


def _warn_bnb_unvalued(tid: str) -> None:
    """One journal warning per trade (first 8 characters of its id): a BNB commission could not be valued (the BNBUSDT price was not readable), so its fee stays unvalued, as before."""
    if tid in _BNB_WARNED:
        return
    if len(_BNB_WARNED) > 2000:
        _BNB_WARNED.clear()
    _BNB_WARNED.add(tid)
    _safe_log("warning", "trade %s: a commission paid in BNB could not be valued (no BNBUSDT price for the minute of the fill); its fee stays unvalued", tid)


def _safe_account_id(ctx) -> str:
    """The account id for a log line, read in a way that cannot raise (an expired ORM object whose reload hits 'database is locked' raises on any attribute read, and that must not turn a log line into an error)."""
    try:
        return str(ctx.account.id)
    except Exception:  # noqa: BLE001
        return "?"


def _safe_log(level: str, message: str, *args) -> None:
    """Log without ever raising."""
    try:
        getattr(logger, level)(message, *args)
    except Exception:  # noqa: BLE001
        pass


def _safe_get(obj, name: str, default="?"):
    """An attribute of an ORM object, or `default` when it cannot be read (an expired object whose reload hits 'database is locked'). Never raises. Used BEFORE a `try` so a failure handler reads nothing from the ORM."""
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001
        return default


def _is_locked(exc: BaseException) -> bool:
    return isinstance(exc, OperationalError) and "database is locked" in str(exc).lower()


async def _db_retry(session: Session, op, *, tries: int = 3, pause: float = 0.25):
    """Run a LOCAL database operation (never an exchange call). A 'database is locked' error is retried at most `tries - 1` more times (two) after a pause of 0.25 s; any other error, and the last locked error, is raised.
    The session is rolled back first only if its transaction cannot continue."""
    for i in range(tries):
        try:
            return op()
        except Exception as exc:  # noqa: BLE001
            if i + 1 >= tries or not _is_locked(exc):
                raise
            try:
                if not session.is_active:
                    session.rollback()
            except Exception:  # noqa: BLE001
                pass
            await _sleep(pause)


async def _ensure_loaded(ctx: "LiveContext", trade: Trade) -> None:
    """Make sure `trade` and `ctx.account` are loaded (after a rollback they are expired and every read is a reload). One read reloads the whole row; a brief lock is waited out as in `_db_retry`. A no-op, with no
    database access, for objects that are already loaded. Raises only if the lock is still there after the retries."""
    await _db_retry(ctx.session, lambda: (trade.status, ctx.account.id))


async def read_funding(ctx: LiveContext, trade: Trade) -> float | None:
    """The Futures funding of this trade so far (signed from the account's side: negative = paid), from the account's own income history, or None when it cannot be read. A Spot trade has none (0.0).
    Read-only; never raises, never changes a trade, never delays an exit decision (docs/safety/net_pnl.md). The account id is read before anything can fail and the handler reads no ORM attribute, so an expired
    object that cannot be reloaded gives None and a guarded log line, never an error out of the close path (docs/safety/funding_never_blocks_close.md)."""
    account_id = _safe_account_id(ctx)
    try:
        if ctx.venue.market_type != "futures":
            return 0.0
        start = int(_aware(trade.opened_at).timestamp() * 1000) - 60_000 if trade.opened_at else 0
        end = int(ctx.now.timestamp() * 1000) + 60_000
        return await ctx.venue.funding_income(start_ms=start, end_ms=end)
    except Exception as exc:  # noqa: BLE001
        _safe_log("info", "account %s: could not read the funding income (%s)", account_id, type(exc).__name__)
        return None


async def refresh_funding(ctx: LiveContext, trade: Trade, *, min_interval_seconds: float = 1800.0) -> float:
    """The funding PAID so far on an open trade (a positive number; funding received counts as 0), re-read at most every `min_interval_seconds`. Used only for the cost buffer of the staged profit lock; a
    failed read returns what is stored (or 0.0): it never blocks anything. It NEVER raises: the stored value is saved with a commit, and a failure of that commit (database locked) or of any attribute read is
    logged and swallowed; the freshly read value is still used for this call, and the next call reads again (docs/safety/funding_never_blocks_close.md)."""
    account_id = _safe_account_id(ctx)
    stored = 0.0
    try:
        stored = trade.funding_quote
        last = _aware(trade.funding_read_at) if trade.funding_read_at else None
        if ctx.venue.market_type == "futures" and (last is None or (ctx.now - last).total_seconds() >= min_interval_seconds):
            read = await read_funding(ctx, trade)
            if read is not None:
                stored = read  # a value read from the exchange is good for this call whether or not it could be saved
                try:
                    _set(ctx.session, trade, funding_quote=read, funding_read_at=ctx.now)
                except Exception:  # noqa: BLE001 - _set has already rolled back; the funding figure is only a cost estimate
                    _safe_log("warning", "account %s: could not save the funding figure; using the value just read", account_id)
        return max(0.0, -(stored or 0.0))
    except Exception:  # noqa: BLE001 - never into the stop and lock path
        _safe_log("warning", "account %s: could not refresh the funding figure; using the last known value", account_id)
        try:
            return max(0.0, -(stored or 0.0))
        except Exception:  # noqa: BLE001
            return 0.0


async def _resolve_spot_quantity(ctx: LiveContext, trade: Trade) -> bool:
    """Establish the bot-attributable base quantity of a Spot fill from
    exchange-confirmed commission data (see SpotVenue.resolve_entry_fee_base)
    and persist it. Bounded retries; returns False if it cannot be
    established, which sends the caller to the emergency path."""
    venue = ctx.venue
    attempts = max(1, ctx.settings.protection_max_attempts)
    account_id = _safe_account_id(ctx)  # read once, before any attempt can fail
    for i in range(attempts):
        try:
            order = await venue.find_order(client_id(trade, "entry"))
            if order is None or not order.is_terminal or order.filled <= 0:
                raise venue_mod.QuantityUnresolvable("entry order state unavailable")
            fee_base = await venue.resolve_entry_fee_base(order)  # type: ignore[attr-defined]
        except (venue_mod.QuantityUnresolvable, ccxt_async.NetworkError, ccxt_async.ExchangeError) as exc:
            _safe_log("warning", "account %s: spot quantity attempt %d/%d unresolved (%s)", account_id, i + 1, attempts, type(exc).__name__)
            if i + 1 < attempts:
                await _sleep(ctx.settings.protection_retry_delay_seconds)
            continue
        _set(
            ctx.session, trade,
            entry_fee_base=fee_base,
            quantity=venue.net_from_fee(order.filled, fee_base),  # type: ignore[attr-defined]
        )
        if order.fee_quote is not None:
            _set(ctx.session, trade, entry_fee_quote=order.fee_quote)
        return True
    return False


async def emergency_close(
    ctx: LiveContext, trade: Trade, *, reason: str = EMERGENCY_REASON_STRUCTURAL, why: str | None = None
) -> Trade:
    """Protection could not be established. Close the exposure now rather
    than leave it unprotected; if even that cannot be verified, go to
    ATTENTION and keep working on it."""
    result = await execute_exit(ctx, trade, reason=reason, emergency=True)
    if result == "closed":
        why = why or "Binance would not accept the protective stop for this trade"
        await _notify(
            ctx,
            f"[{_mode_tag(ctx)}] Safety exit on {_pair(ctx, trade)}: {why}, "
            f"so the bot closed the position immediately instead of leaving it unprotected.\n"
            + pnl_labels.exit_line(trade.entry_price, trade.exit_price, trade.pnl, on=ctx.settings.pnl_labels, quote=pnl_labels.quote_of(_pair(ctx, trade))),
        )
        return trade
    await mark_attention(ctx, trade, ATTN_UNPROTECTED)
    return trade


async def mark_attention(ctx: LiveContext, trade: Trade, reason: str) -> None:
    """Move to ATTENTION and alert ONCE per episode. The episode is
    remembered by `attention_reason` (set here, cleared whenever the trade
    is resolved), not by status, because recovery attempts legitimately
    pass through `closing`/`protecting` on the way back to attention."""
    first_alert = trade.attention_reason is None
    if trade.status in (TRADE_CLOSED, TRADE_VOID):
        return
    _cas(
        ctx.session, trade, (TRADE_PENDING, TRADE_PROTECTING, TRADE_OPEN, TRADE_CLOSING, TRADE_ATTENTION), TRADE_ATTENTION,
        attention_reason=reason,
        protection_status=PROTECTION_MISSING if reason == ATTN_UNPROTECTED else trade.protection_status,
    )
    if first_alert:
        await _notify(
            ctx,
            f"ATTENTION: your MBA Bot needs a safety check on your {_pair(ctx, trade)} position. New trades are "
            "on hold until it is resolved. The bot is retrying automatically; please also check your Binance account.",
        )


async def _clear_attention(ctx: LiveContext, trade: Trade) -> None:
    await _notify(ctx, "Resolved: your MBA Bot safety check is clear and normal monitoring has resumed.")


# --- exit ------------------------------------------------------------------------------


async def _exit_fills(ctx: LiveContext, trade: Trade) -> list[tuple[float, float]]:
    """(quantity, price) of everything that has already exited this trade,
    from the exchange's own records."""
    return (await _exit_fills_and_fees(ctx, trade, want_fee=False))[0]


async def _exit_fills_and_fees(ctx: LiveContext, trade: Trade, *, want_fee: bool = True) -> tuple[list[tuple[float, float]], float | None]:
    """_exit_fills plus the actual commission of those fills in the quote currency (None unless every fill's fee is exactly known; docs/safety/fee_capture.md)."""
    venue = ctx.venue
    if venue.market_type == "futures":
        # 2 minutes of slack for clock skew; realized_exit takes newest fills first.
        since = int(_aware(trade.opened_at).timestamp() * 1000) - 120_000 if trade.opened_at else 0
        realized = await venue.realized_exit(side=trade.side, since_ms=since, max_quantity=trade.quantity)  # type: ignore[attr-defined]
        fee = None
        if realized and want_fee:  # the extra trade-history read is only for the final record, never on an exit path
            fee = await _fee_from_fills(venue, trade, order_side=venue._stop_side(trade.side), quantity=realized[0])  # type: ignore[attr-defined]
        return ([realized] if realized else []), fee
    fills: list[tuple[float, float]] = []
    fees: list[float | None] = []
    for n in range(1, (trade.protection_attempt or 0) + 1):
        prot = await venue.get_protection(kind=trade.protective_kind, client_id=client_id(trade, "stop", n))
        if prot is not None and prot.filled > 0:
            fills.append((prot.filled, prot.average or prot.limit_price or trade.stop_loss_price))
            fees.append(prot.fee_quote)
    for n in range(1, (trade.exit_attempt or 0) + 1):
        order = await venue.find_order(client_id(trade, "exit", n))
        if order is not None and order.filled > 0:
            fills.append((order.filled, order.average or trade.stop_loss_price))
            fees.append(order.fee_quote)
    total = None if (not fees or any(f is None for f in fees)) else sum(fees)  # type: ignore[arg-type]
    return fills, total


async def _finalize(ctx: LiveContext, trade: Trade, *, reason: str, fallback_price: float, protection: str) -> bool:
    await _ensure_loaded(ctx, trade)  # an expired trade (after a rollback) is reloaded here, waiting out a brief lock, before anything is read from it
    ctx.venue.fee_other_total = {}  # commissions paid in BNB or another asset the bot does not value, collected as the fee reads below run
    fills, exit_fee_quote = await _exit_fills_and_fees(ctx, trade)
    extra: dict = {}
    if ctx.venue.market_type == "futures" and trade.entry_fee_quote is None and fills:
        # The trade is closed and nothing waits on this read: record the entry commission too (a Futures order response carries none).
        entry_fee = await _fee_from_fills(ctx.venue, trade, order_side="buy" if trade.side == "long" else "sell", quantity=trade.quantity)
        if entry_fee is not None:
            extra["entry_fee_quote"] = entry_fee
    qty = sum(q for q, _ in fills)
    if qty > 0:
        exit_price = sum(q * p for q, p in fills) / qty
    else:
        exit_price, qty = fallback_price, trade.quantity
        exit_fee_quote = None  # a price assumed from the fallback has no fills behind it, so no fee is claimed
    other = {a: v for a, v in (getattr(ctx.venue, "fee_other_total", None) or {}).items() if v > 0}
    stored_asset, stored_amount = _safe_get(trade, "fee_asset", None), _safe_get(trade, "fee_asset_amount", None)
    entry_share_reread = ctx.venue.market_type == "futures" and trade.entry_fee_quote is None  # in that case the reads above already included the entry fills
    mixed = False
    if stored_asset and not entry_share_reread:  # the entry's own unvalued commission, recorded when the entry filled, joins the exit's
        if stored_asset == "MIXED" or stored_amount is None:
            mixed = True
        else:
            other[stored_asset] = other.get(stored_asset, 0.0) + stored_amount
    if other or mixed:
        single = len(other) == 1 and not mixed
        extra["fee_asset"] = next(iter(other)) if single else "MIXED"
        extra["fee_asset_amount"] = sum(other.values()) if single else None
    funding = await read_funding(ctx, trade)  # a failed read leaves NULL (unknown); it can never keep the trade open
    if funding is not None:
        extra["funding_quote"] = funding
        extra["funding_read_at"] = ctx.now
    await _ensure_loaded(ctx, trade)  # a rollback during the reads above must not stop the close from being recorded
    entry_fill = await _entry_fill_for_close(ctx, trade)  # a trade whose entry was not read back in this process (a restart, or an emergency close right after the entry): the entry price is read once here
    entry_for_pnl = trade.entry_price
    if entry_fill is not None:
        entry_for_pnl = extra["entry_price"] = entry_fill.price
    pnl = _pnl(trade.side, entry_for_pnl, exit_price, qty)
    # The close is the one write that must not be lost to a brief lock: only the LOCAL write is retried (at most two more times); no exchange call is repeated.
    moved = await _db_retry(
        ctx.session,
        lambda: _cas(
            ctx.session, trade, (TRADE_OPEN, TRADE_PROTECTING, TRADE_ATTENTION, TRADE_CLOSING), TRADE_CLOSED,
            exit_price=exit_price, pnl=pnl, closed_at=ctx.now, close_reason=reason,
            protection_status=protection, attention_reason=None, exit_fee_quote=exit_fee_quote, **extra,
        ),
    )
    if moved:
        from . import take_profit_run  # local import: take_profit_run uses this module

        take_profit_run.close_rows(ctx.session, trade, ctx.settings)  # level rows still open become `skipped`; never raises
    return moved


async def finalize_exchange_close(ctx: LiveContext, trade: Trade, *, reason: str) -> None:
    """The exposure is already gone on the exchange (stop fired, or closed
    outside the bot). Record it - never send another order."""
    await _ensure_loaded(ctx, trade)
    was_attention = trade.status == TRADE_ATTENTION or trade.attention_reason is not None
    account_id = _safe_account_id(ctx)
    # Make sure no resting bot order survives to affect a future position.
    await _clear_leftover_orders(ctx, account_id, owns_target=trade.target_price is not None, closing_trade_id=str(trade.id))
    protection = PROTECTION_TRIGGERED if reason == "exchange_stop_triggered" else PROTECTION_CANCELLED
    fallback = trade.target_price if (reason == "take_profit_market" and trade.target_price is not None) else trade.stop_loss_price
    if await _finalize(ctx, trade, reason=reason, fallback_price=fallback, protection=protection):
        label = {"exchange_stop_triggered": "stop-loss triggered at Binance", "take_profit_market": "take profit triggered at Binance"}.get(reason, "closed on Binance")
        await _notify(
            ctx,
            f"[{_mode_tag(ctx)}] Exited {trade.side.upper()} {_pair(ctx, trade)} ({label})\n"
            + pnl_labels.exit_line(trade.entry_price, trade.exit_price, trade.pnl, on=ctx.settings.pnl_labels, quote=pnl_labels.quote_of(_pair(ctx, trade))),
        )
        if was_attention:
            await _clear_attention(ctx, trade)


async def _clear_leftover_orders(ctx: LiveContext, account_id: str, *, owns_target: bool = False, closing_trade_id: str | None = None) -> None:
    """Cancel every bot-prefixed order still resting on the trade's symbol (the customer's own orders are never touched). Best effort: a failure is logged and never stops the close.
    A trade that owned an exchange-held target (a closePosition order that could close a LATER position) is also READ BACK: an order still listed is cancelled once more and, if it is still there, the owner is alerted; the
    recovery loop keeps sweeping that symbol for a few minutes (exchange_target.sweep_leftovers)."""
    from . import exchange_target

    try:
        spare = exchange_target.spared_client_ids(ctx, except_trade_id=closing_trade_id)  # another trade open on this symbol keeps its stop and target
    except Exception:  # noqa: BLE001 - the cleanup of a closed trade's orders is the first duty; an unreadable row must not stop it
        spare = set()
    try:
        for cid, cond in await ctx.venue.list_open_bot_orders():
            if cid not in spare:
                await ctx.venue.cancel_by_client_id(cid, conditional=cond)
    except Exception:  # noqa: BLE001
        _safe_log("warning", "account %s: could not clear leftover orders after close", account_id)
    if not owns_target:
        return
    left = None
    try:
        left = [x for x in await ctx.venue.list_open_bot_orders() if x[0] not in spare]
        for cid, cond in list(left or []):
            try:
                await ctx.venue.cancel_by_client_id(cid, conditional=cond)
            except Exception:  # noqa: BLE001
                _safe_log("warning", "account %s: a leftover order would not cancel", account_id)
        if left:
            left = [x for x in await ctx.venue.list_open_bot_orders() if x[0] not in spare]
    except Exception:  # noqa: BLE001
        _safe_log("warning", "account %s: could not read back the leftover orders after close", account_id)
        left = left or ["unreadable"]
    if left:
        _safe_log("warning", "account %s: bot order(s) possibly still on the book after the close (leftover_not_cancelled)", account_id)
        try:
            await exchange_target._alert_owner(ctx, "A bot conditional order may still be on the book after a trade closed and could not be cancelled or read back (leftover_not_cancelled). It could close a position opened by hand. Check open orders on Binance and cancel it.")
        except Exception:  # noqa: BLE001
            pass


async def execute_exit(
    ctx: LiveContext, trade: Trade, *, reason: str, emergency: bool = False, price_hint: float | None = None
) -> str:
    """The ONLY path that closes live exposure. Returns 'closed', 'busy'
    (another worker holds the lease), or 'deferred' (could not finish
    safely now; trade stays `closing`/`attention`, retried by reconcile)."""
    venue, session = ctx.venue, ctx.session
    was_attention = trade.status == TRADE_ATTENTION or trade.attention_reason is not None
    account_id = _safe_account_id(ctx)  # read once, before anything can fail: the failure handlers below read nothing from the database

    if trade.status in (TRADE_OPEN, TRADE_PROTECTING, TRADE_ATTENTION):
        if not _cas(session, trade, (TRADE_OPEN, TRADE_PROTECTING, TRADE_ATTENTION), TRADE_CLOSING, close_reason=reason):
            return "busy"
    elif trade.status != TRADE_CLOSING:
        return "busy"  # pending/closed/void: nothing this path may do
    reason = trade.close_reason or reason

    # -- 1. take the protective stop out of play, and learn if it already ran
    stop_executed = False
    if trade.protective_order_id or trade.protective_kind or (trade.protection_attempt or 0) > 0:
        stop_cid = client_id(trade, "stop", trade.protection_attempt or 1)
        try:
            final = await venue.cancel_protection(kind=trade.protective_kind or venue.default_kind, client_id=stop_cid)
        except Exception as exc:
            _safe_log("warning", "account %s: could not confirm protective order cancelled (%s)", account_id, type(exc).__name__)
            if venue.market_type == "spot":
                # A resting stop still reserves the base asset and may still
                # fire: selling on top of it is exactly the double exit.
                return "deferred"
            final = None  # Futures: reduceOnly makes the exit safe regardless
        stop_executed = final is not None and (final.state in ("filled", "triggered") or final.filled > 0)
    # -- 2. exchange truth
    try:
        if venue.market_type == "futures":
            signed = await venue.signed_position()  # type: ignore[attr-defined]
            want = 1.0 if trade.side == "long" else -1.0
            if signed != 0 and (signed > 0) != (want > 0):
                await mark_attention(ctx, trade, ATTN_SIDE_MISMATCH)
                return "deferred"
            remaining = min(abs(signed), trade.quantity)
        else:
            sold = sum(q for q, _ in await _exit_fills(ctx, trade))
            expected = max(trade.quantity - sold, 0.0)
            remaining = min(expected, await venue.exposure())
    except Exception as exc:
        _safe_log("warning", "account %s: could not read exchange state for exit (%s)", account_id, type(exc).__name__)
        return "deferred"

    rules = venue._require_ready()
    exitable = venue_mod.floor_to_step(remaining, rules.market_step)
    if exitable < max(rules.market_min_qty, rules.min_qty) or exitable <= 0:
        # Nothing (above the exchange's tradable minimum) is left to close.
        return await _record_exit(
            ctx, trade, reason=reason, stop_executed=stop_executed, price_hint=price_hint, emergency=emergency, was_attention=was_attention
        )

    # -- 3. the exit order, deterministic and idempotent
    tries = max(1, ctx.settings.protection_max_attempts) if emergency else 1
    for t in range(tries):
        if not trade.exit_attempt:
            _set(session, trade, exit_attempt=1)
        if trade.exit_attempt > MAX_EXIT_ATTEMPTS:
            await mark_attention(ctx, trade, ATTN_EXIT_FAILED)
            return "deferred"
        cid = client_id(trade, "exit", trade.exit_attempt)
        try:
            order = await venue.find_order(cid)
            if order is None:
                order = await venue.place_exit(trade.side, exitable, cid)
            if not order.is_terminal:
                order = await venue.await_final(
                    cid, attempts=ctx.settings.entry_resolve_attempts, delay=ctx.settings.entry_resolve_delay_seconds
                ) or order
        except Exception as exc:
            _safe_log("warning", "account %s: exit order attempt failed (%s)", account_id, type(exc).__name__)
            if emergency and t + 1 < tries and _is_transient(exc):
                await _sleep(ctx.settings.protection_retry_delay_seconds)
                continue
            return "deferred"
        if not order.is_terminal:
            return "deferred"
        if order.filled <= 0:
            _set(session, trade, exit_attempt=trade.exit_attempt + 1)  # burned: fresh id next time
            if emergency and t + 1 < tries:
                continue
            return "deferred"
        _set(session, trade, exit_order_id=order.order_id)
        break
    else:
        return "deferred"

    # -- 4. verify, then record
    # What is still the bot's to close: the part of its own quantity not yet
    # closed, but never more than the exchange still holds (Futures position /
    # Spot free base). The exchange figure alone is NOT the test: it may
    # include the customer's own units (Spot) or an enlarged position
    # (Futures) that the bot must never touch, and on Spot the bot's stored
    # quantity can be a gross figure when the commission was unconfirmed.
    try:
        done = sum(q for q, _ in await _exit_fills(ctx, trade))
        left = min(max(trade.quantity - done, 0.0), await venue.exposure())
    except Exception:
        return "deferred"
    if venue_mod.floor_to_step(left, rules.market_step) >= max(rules.market_min_qty, rules.min_qty):
        _set(session, trade, exit_attempt=trade.exit_attempt + 1)  # partial: next pass closes the remainder with a fresh id
        return "deferred"
    return await _record_exit(
            ctx, trade, reason=reason, stop_executed=stop_executed, price_hint=price_hint, emergency=emergency, was_attention=was_attention
        )


async def tp_send_partial(ctx: LiveContext, trade: Trade, *, level: int, attempt: int, qty: float) -> tuple[str, "venue_mod.OrderInfo | None", str]:
    """The ONE exchange call of the take-profit layer that closes part of a position (docs/safety/take_profit_management.md): a reduceOnly MARKET order of `qty` with the deterministic id of (trade, level, attempt).
    Returns (outcome, order, detail): 'filled' (terminal with a fill), 'open' (not terminal yet), 'rejected' (Binance clearly refused, or the order ended with no fill: nothing was done) or 'unknown' (the outcome is not
    known: nothing is retried until the order and the position have been read back). It first looks the order up by its id, so a second call for the same (trade, level, attempt) never sends a second order.
    Second gate: refuses (RuntimeError, nothing sent) unless the mode allows this kind of trade to execute and the trade is a Futures trade that is not paper. The first gate is in take_profit_run."""
    kind = take_profit.kind_of(is_paper=bool(trade.is_paper), is_demo=bool(ctx.is_demo or trade.is_demo))
    if trade.is_paper or ctx.venue.market_type != "futures" or take_profit.mode_for(ctx.settings.take_profit_mode, ctx.settings.take_profit_live_enabled, kind) != take_profit.DO_EXECUTE:
        raise RuntimeError("a take-profit order is not allowed in this mode for this trade")
    venue = ctx.venue
    cid = tp_client_id(trade, level, attempt)
    try:
        order = await venue.find_order(cid)
        if order is None:
            order = await venue.place_exit(trade.side, qty, cid)
        if not order.is_terminal:
            order = await venue.await_final(cid, attempts=ctx.settings.entry_resolve_attempts, delay=ctx.settings.entry_resolve_delay_seconds) or order
    except Exception as exc:  # noqa: BLE001
        detail = venue_mod.describe_failure(exc, "take-profit order")
        return ("rejected" if is_definitive_rejection(exc) else "unknown"), None, detail
    if not order.is_terminal:
        return "open", order, ""
    if order.filled <= 0:
        return "rejected", order, "the order ended with no fill"
    return "filled", order, ""


async def _record_exit(
    ctx: LiveContext,
    trade: Trade,
    *,
    reason: str,
    stop_executed: bool,
    price_hint: float | None,
    emergency: bool,
    was_attention: bool = False,
) -> str:
    if stop_executed:
        reason = "exchange_stop_triggered"
    protection = PROTECTION_TRIGGERED if stop_executed else PROTECTION_CANCELLED
    if not await _finalize(ctx, trade, reason=reason, fallback_price=price_hint or trade.stop_loss_price, protection=protection):
        return "busy"
    await _clear_leftover_orders(ctx, _safe_account_id(ctx), owns_target=trade.target_price is not None, closing_trade_id=str(trade.id))  # a stop whose cancel could not be confirmed must not outlive the trade
    if not emergency:
        label = {
            "exchange_stop_triggered": "stop-loss triggered at Binance",
            "stop_loss": "stop-loss",
            "stop_limit_gap": "stop-loss",
            "crossover_exit": "crossover exit",
            "profit_target": "profit target",
            "channel_exit": "channel exit",
            "trailing_stop": "trailing stop",
            "rsi_exit": "RSI back to 50",
            "time_stop": "time stop",
            "profit_lock": "profit lock",
            "take_profit": "take profit",
            "take_profit_market": "take profit",
            "take_profit_immediate": "take profit",
        }.get(reason, "closed")
        await _notify(
            ctx,
            f"[{_mode_tag(ctx)}] Exited {trade.side.upper()} {_pair(ctx, trade)} ({label})\n"
            + pnl_labels.exit_line(trade.entry_price, trade.exit_price, trade.pnl, on=ctx.settings.pnl_labels, quote=pnl_labels.quote_of(_pair(ctx, trade))),
        )
    if was_attention:
        await _clear_attention(ctx, trade)
    return "closed"


# A move that failed is not retried at once, per trade: 5 minutes after the first failure, 15 after the second, 30 from the third on (it used to be retried every round, about every 5 minutes, for hours). A single
# transient failure therefore costs 5 minutes, a repeating one at most one try every 30. In memory, like the lock's own spacing: one early retry after a restart.
MOVE_RETRY_BACKOFF_SCHEDULE = (300, 900, 1800)


def move_backoff_seconds(failures: int) -> int:
    """How long to wait after the given number of consecutive failures (1 -> 5 minutes, 2 -> 15, 3 or more -> 30)."""
    return MOVE_RETRY_BACKOFF_SCHEDULE[min(max(failures, 1), len(MOVE_RETRY_BACKOFF_SCHEDULE)) - 1]
_MOVE_FAILURES: dict[str, tuple[int, datetime]] = {}  # trade id -> (consecutive failures, time of the last one)


def move_failures(trade_id) -> int:
    """Consecutive failed stop moves recorded for a trade (0 after a success, or when none failed)."""
    return _MOVE_FAILURES.get(str(trade_id), (0, None))[0]


def _move_backed_off(trade_id: str, now: datetime) -> bool:
    entry = _MOVE_FAILURES.get(trade_id)
    if entry is None:
        return False
    last = entry[1] if entry[1].tzinfo else entry[1].replace(tzinfo=timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return (now - last).total_seconds() < move_backoff_seconds(entry[0])


def _note_move_failure(trade_id: str, now: datetime) -> int:
    count = _MOVE_FAILURES.get(trade_id, (0, now))[0] + 1
    _MOVE_FAILURES[trade_id] = (count, now)
    if len(_MOVE_FAILURES) > 512:  # a closed trade never clears its entry: drop the oldest
        for key in sorted(_MOVE_FAILURES, key=lambda k: _MOVE_FAILURES[k][1])[:128]:
            _MOVE_FAILURES.pop(key, None)
    return count


_DIAG_CLASS = re.compile(r"error_class=(\w+)")
_DIAG_CODE = re.compile(r"code=(-?\d+|None)")


def stop_move_line(trade_id: str, old: float, new: float, ok: bool, *, reason: str, kind: str | None = None, exc: BaseException | None = None) -> str:
    """The one journal line every attempted stop move writes, so a review can count them: the trade (first 8 characters), the old and the new stop, success or failure, and for a failure the error class and the
    Binance code of the LAST refusal (a move that tried closePosition and then reduceOnly reports the second). Nothing else of the exception is written: no message, no request, no key."""
    base = f"stop_move trade={str(trade_id)[:8]} old={old:.8g} new={new:.8g} result={'success' if ok else 'failure'} reason={reason}"
    if ok:
        return base + f" kind={kind or '-'}"
    cls, code = type(exc).__name__ if exc is not None else "-", "None"
    diag = getattr(exc, "protection_diag", None)
    if isinstance(diag, str) and _DIAG_CLASS.findall(diag):
        cls, code = _DIAG_CLASS.findall(diag)[0], (_DIAG_CODE.findall(diag) or ["None"])[0]  # the diag starts with the final attempt (reduceOnly) and appends the first (closePosition)
    elif exc is not None:
        info = venue_mod.exchange_error_info(exc)
        cls, code = info["error_class"], str(info["code"])
    return base + f" error_class={cls} code={code}"


async def move_stop(ctx: LiveContext, trade: Trade, *, new_stop: float, current_price: float, reason: str = "trailing_stop", allow_same_level: bool = False) -> str:
    """Move a live trade's protective stop to `new_stop` (docs/safety/live_donchian.md). It only ever moves in the FAVOURABLE direction (up for a long, down for a short) and stays on the losing side
    of the current price. The position is never without a stop: the NEW stop is placed first and read back resting, only then does the trade record it, and only then is the OLD one cancelled. If
    placing or verifying the new stop fails, the old stop is untouched, the trade stays open and protected, and the customer is told once. Returns 'moved', 'kept' (a move was tried and failed),
    'skipped' (nothing to do or not allowed) or 'busy' (another worker changed the trade). Never gated by the kill switch (it reduces risk) and never places an entry.
    A move that failed is not tried again at once for that trade (5 minutes after the first failure, 15 after the second, 30 from the third on: MOVE_RETRY_BACKOFF_SCHEDULE); the journal line counts the consecutive failures and carries the sanitized error (class, Binance code, message), and the
    customer is told at most once per 6 hours. `reason` only words that message ("profit_lock", "take_profit" or the default trailing stop).
    `allow_same_level` (the take-profit layer only): the stop may equal the one that rests, to REPLACE it by a new one at the same level (a `reduceOnly` stop sized for a bigger position becomes a `closePosition` stop,
    which Binance sizes to what is left); a stop that is worse than the resting one is still refused."""
    venue, session = ctx.venue, ctx.session
    if trade.status != TRADE_OPEN or trade.protection_status != PROTECTION_PROTECTED or not trade.protection_attempt:
        return "skipped"
    try:
        stop = venue.round_stop(new_stop, side=trade.side)
    except Exception:  # noqa: BLE001
        return "skipped"
    long_side = trade.side == "long"
    if allow_same_level:
        if not (stop >= trade.stop_loss_price if long_side else stop <= trade.stop_loss_price):
            return "skipped"  # never loosened
    elif not (stop > trade.stop_loss_price if long_side else stop < trade.stop_loss_price):
        return "skipped"  # never loosened, never the same level
    if not (stop < current_price if long_side else stop > current_price):
        return "skipped"  # it must stay on the losing side of the price, or it would trigger at once
    old_attempt, old_kind = trade.protection_attempt, trade.protective_kind
    old_cid = client_id(trade, "stop", old_attempt)
    new_cid = client_id(trade, "stop", old_attempt + 1)
    move_key = str(_safe_get(trade, "id", "?"))
    if _move_backed_off(move_key, ctx.now):
        return "kept"  # a failed move waits out its back-off (move_backoff_seconds): nothing is sent to the exchange now
    # Everything the failure handler needs is read here, before the exchange calls that can fail: it then reads nothing from the database, so a failed move still cancels a possibly placed new stop and still tells the customer.
    account_id = _safe_account_id(ctx)
    alert_pair = _safe_get(trade, "pair", None) or _safe_get(ctx.account, "pair", "-")
    alert_trade_id = _safe_get(trade, "id", "?")
    old_stop_value = _safe_get(trade, "stop_loss_price", 0.0)
    owns_target = _safe_get(trade, "target_price", None) is not None  # read here, before any exchange call: the failure handler below must read nothing from the trade
    if reason == "profit_lock":
        alert_text = (
            f"[{_mode_tag(ctx)}] Could not move the stop on {_pair(ctx, trade)} to the profit-lock level {stop:.4f}. Your existing stop-loss at {trade.stop_loss_price:.4f} is still in place. "
            f"Until the move works, the profit lock is being run by the bot and not by a resting stop: if the price falls to {stop:.4f} the bot closes the trade at the market, but no stop rests at Binance at that level. The bot tries again in a few minutes, and less often if it keeps failing (at most every 30 minutes)."
        )
    elif reason == "take_profit":
        alert_text = (
            f"[{_mode_tag(ctx)}] Could not move the stop on {_pair(ctx, trade)} to {stop:.4f} after a take-profit step. Your existing stop-loss at {trade.stop_loss_price:.4f} is still in place and protects the position. "
            f"The bot tries again in a few minutes, and less often if it keeps failing (at most every 30 minutes); no further partial close is sent while the stop cannot be made to fit the remaining position."
        )
    else:
        alert_text = (
            f"[{_mode_tag(ctx)}] Could not move the trailing stop on {_pair(ctx, trade)} to {stop:.4f}. Your existing stop-loss at {trade.stop_loss_price:.4f} is still in place. "
            f"The new level is not resting at Binance as a stop. The bot tries again in a few minutes, and less often if it keeps failing (at most every 30 minutes)."
        )
    try:
        await venue.protection_precheck(side=trade.side, stop_price=stop)
        try:
            placed = await venue.place_protection(side=trade.side, quantity=trade.quantity, stop_price=stop, client_id=new_cid, entry_price=trade.entry_price)
        except Exception as first:  # noqa: BLE001
            # The stop wins: if the exchange refused the new stop for want of a conditional-order slot or because a second closePosition order is resting (-4045, -4130) and the trade owns a target, the target is
            # cancelled and read back, the stop is tried once more, and the check re-places the target afterwards (or sets take_profit_unavailable). A stop move and the profit lock are never blocked by the target.
            from . import exchange_target

            if not (owns_target and await exchange_target.make_room_for_stop(ctx, trade, first)):
                raise
            placed = await venue.place_protection(side=trade.side, quantity=trade.quantity, stop_price=stop, client_id=new_cid, entry_price=trade.entry_price)
        verified = await venue.get_protection(kind=placed.kind, client_id=new_cid)
        if verified is None or not verified.is_resting:
            raise RuntimeError("the new protective order is not resting")
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the old stop stays
        _safe_log("warning", "%s", stop_move_line(move_key, old_stop_value, stop, False, reason=reason, exc=exc))
        failures = _note_move_failure(move_key, ctx.now)
        _safe_log(
            "warning",
            "account %s: trailing stop move to %.4f failed (%s); consecutive failures %d; the existing stop stays; next try in %d minutes; %s",
            account_id, stop, type(exc).__name__, failures, move_backoff_seconds(failures) // 60,
            getattr(exc, "protection_diag", None) or venue_mod.describe_failure(exc, "stop move"),
        )
        try:  # an order that may have been placed but not verified must not be left to add a second, unrecorded stop
            await venue.cancel_by_client_id(new_cid, conditional=True)
        except Exception:  # noqa: BLE001
            pass
        if protection_guard.should_alert(account_id, alert_pair, f"trail_failed:{alert_trade_id}", now=ctx.now, repeat_hours=6.0):
            await _notify(ctx, alert_text)
        return "kept"
    old_stop_price = old_stop_value
    moved = _cas(
        session, trade, (TRADE_OPEN,), TRADE_OPEN,
        stop_loss_price=stop, protection_attempt=old_attempt + 1, protective_order_id=verified.order_id, protective_kind=verified.kind,
        protective_limit_price=verified.limit_price, protection_verified_at=ctx.now,
    )
    if not moved:
        _safe_log("warning", "%s", stop_move_line(move_key, old_stop_price, stop, False, reason=reason, exc=RuntimeError("the trade changed state during the move")))
        try:
            await venue.cancel_by_client_id(new_cid, conditional=True)
        except Exception:  # noqa: BLE001
            pass
        return "busy"
    _safe_log("info", "%s", stop_move_line(move_key, old_stop_price, stop, True, reason=reason, kind=verified.kind))
    try:
        await venue.cancel_protection(kind=old_kind, client_id=old_cid)  # reads the final state of the old stop
    except Exception as exc:  # noqa: BLE001 - two stops resting is safe; the leftover is cleared when the trade closes
        logger.warning("account %s: the previous protective stop could not be cancelled after a trailing move (%s); it is cleared when the trade closes", ctx.account.id, type(exc).__name__)
    _MOVE_FAILURES.pop(move_key, None)
    return "moved"


# --- reconciliation -------------------------------------------------------------------


async def _protection_state(ctx: LiveContext, trade: Trade) -> ProtectionOrder | None:
    if (trade.protection_attempt or 0) <= 0:
        return None
    return await ctx.venue.get_protection(
        kind=trade.protective_kind, client_id=client_id(trade, "stop", trade.protection_attempt)
    )


async def reconcile_trade(ctx: LiveContext, trade: Trade) -> Trade:
    """Bring one non-terminal LIVE trade in line with Binance. Safe to run
    any number of times, from startup, the main loop and the fast recovery
    loop. Returns the (possibly now terminal) trade."""
    venue = ctx.venue
    status = trade.status
    if status in (TRADE_CLOSED, TRADE_VOID):
        return trade

    if status == TRADE_PENDING or (status == TRADE_ATTENTION and trade.entry_order_id is None):
        # Entry never resolved to a known order: nothing here may be
        # adopted as "ours" until Binance shows the order by client id.
        return await _reconcile_pending(ctx, trade)

    if status == TRADE_PROTECTING:
        return await _recover_protection(ctx, trade)

    if status == TRADE_CLOSING:
        # A trade that is STILL closing on a later pass means the previous
        # attempt could not finish: surface it rather than loop silently.
        result = await execute_exit(ctx, trade, reason=trade.close_reason or "crossover_exit")
        if result == "deferred" and trade.status == TRADE_CLOSING:
            await mark_attention(ctx, trade, ATTN_EXIT_FAILED)
        return trade

    # open / attention: compare with exchange truth
    position: float | None = None
    if venue.market_type == "futures":
        position = await venue.signed_position()  # type: ignore[attr-defined]
        if position == 0:
            prot = await _protection_state(ctx, trade)
            fired = prot is not None and prot.state in ("filled", "triggered")
            reason = "exchange_stop_triggered" if fired else "externally_closed"
            if trade.target_price is not None:  # the exchange-held target may have been what closed it
                from . import exchange_target

                reason = (await exchange_target.reason_when_flat(ctx, trade, stop_fired=fired)) or reason
            await finalize_exchange_close(ctx, trade, reason=reason)
            return trade
        want_long = trade.side == "long"
        if (position > 0) != want_long:
            await mark_attention(ctx, trade, ATTN_SIDE_MISMATCH)
            return trade

    prot = await _protection_state(ctx, trade)
    if prot is not None and prot.is_resting:
        if prot.state == "partial":
            return trade  # a triggered stop-limit is mid-fill; let it work
        _set(ctx.session, trade, protection_verified_at=ctx.now, protection_status=PROTECTION_PROTECTED)
        if trade.status == TRADE_ATTENTION:
            _cas(ctx.session, trade, (TRADE_ATTENTION,), TRADE_OPEN, attention_reason=None)
            await _clear_attention(ctx, trade)
        await _cleanup_stale(ctx, trade)
        if trade.target_price is not None:  # every round: the target exists and matches, or it is repaired by its deterministic id (exchange_target.check)
            from . import exchange_target

            try:
                await exchange_target.check(ctx, trade)
            except Exception as exc:  # noqa: BLE001
                _safe_log("warning", "account %s: the exchange take-profit check failed (%s); the stop is unchanged", _safe_account_id(ctx), type(exc).__name__)
        return trade

    if prot is not None and (prot.state in ("filled", "triggered") or prot.filled > 0):
        if venue.market_type == "futures":
            # triggered but a position remains: finish closing what is left
            await execute_exit(ctx, trade, reason="stop_loss")
            return trade
        sold = prot.filled
        if sold >= trade.quantity - venue._require_ready().step:
            await finalize_exchange_close(ctx, trade, reason="exchange_stop_triggered")
        else:
            await execute_exit(ctx, trade, reason="stop_loss")
        return trade

    # Protection is absent or was cancelled with nothing executed.
    if venue.market_type == "spot":
        free = await venue.exposure()
        rules = venue._require_ready()
        if free < rules.min_qty:
            await finalize_exchange_close(ctx, trade, reason="externally_closed")
            return trade
    return await _recover_protection(ctx, trade)


async def _recover_protection(ctx: LiveContext, trade: Trade) -> Trade:
    venue = ctx.venue
    if venue.market_type == "futures":
        position = await venue.signed_position()  # type: ignore[attr-defined]
        if position == 0:
            await finalize_exchange_close(ctx, trade, reason="externally_closed")
            return trade
    was_attention = trade.status == TRADE_ATTENTION or trade.attention_reason is not None
    if trade.status == TRADE_OPEN:
        _cas(ctx.session, trade, (TRADE_OPEN,), TRADE_PROTECTING, protection_status=PROTECTION_MISSING)
    return await _protect_or_emergency(ctx, trade, announce_entry=False, was_attention=was_attention)


async def _reconcile_pending(ctx: LiveContext, trade: Trade) -> Trade:
    venue = ctx.venue
    order = await venue.find_order(client_id(trade, "entry"))
    if order is not None:
        return await _after_entry(ctx, trade, order)
    age = (ctx.now - _aware(trade.opened_at)).total_seconds()
    if age < ctx.settings.entry_unknown_void_after_seconds:
        return trade  # may still be in flight at Binance
    if venue.market_type == "futures":
        position = await venue.signed_position()  # type: ignore[attr-defined]
        if position != 0:
            await mark_attention(ctx, trade, ATTN_ORPHAN_POSITION)
            return trade
    _cas(ctx.session, trade, (TRADE_PENDING, TRADE_ATTENTION), TRADE_VOID, closed_at=ctx.now, close_reason="entry_not_found")
    return trade


async def _cleanup_stale(ctx: LiveContext, trade: Trade) -> None:
    """Cancel bot-prefixed open orders that don't belong to this trade's
    current protective stop. Best effort: never fails the cycle."""
    try:
        keep = {client_id(trade, "stop", trade.protection_attempt or 0)}
        if trade.target_price is not None:  # a trade that owns a target keeps its target id (exchange_target.py)
            keep.add(client_id(trade, "target", trade.target_seq or 1))
        for cid, cond in await ctx.venue.list_open_bot_orders():
            if cid not in keep:
                logger.warning("account %s: cancelling stale bot order", ctx.account.id)
                await ctx.venue.cancel_by_client_id(cid, conditional=cond)
    except Exception as exc:
        logger.warning("account %s: stale-order cleanup skipped (%s)", ctx.account.id, type(exc).__name__)


async def monitor_trade(ctx: LiveContext, trade: Trade, *, crossover_exit: bool, current_price: float) -> Trade:
    """Per-cycle decisions on a healthy, protected live trade: the software
    backstop for a stop that has not fired when it should have, and the
    strategy's opposite-crossover exit. Both go through `execute_exit`."""
    if trade.status != TRADE_OPEN or trade.protection_status != PROTECTION_PROTECTED:
        return trade
    grace = ctx.settings.protection_software_grace_pct / 100.0
    if trade.protective_kind == KIND_SPOT_LIMIT and trade.protective_limit_price:
        # A stop-LIMIT that price has gapped through will never fill.
        gapped = current_price <= trade.protective_limit_price
        reason = "stop_limit_gap"
    elif trade.side == "long":
        gapped = current_price <= trade.stop_loss_price * (1.0 - grace)
        reason = "stop_loss"
    else:
        gapped = current_price >= trade.stop_loss_price * (1.0 + grace)
        reason = "stop_loss"
    if gapped:
        await execute_exit(ctx, trade, reason=reason, price_hint=current_price)
    elif crossover_exit:
        await execute_exit(ctx, trade, reason="crossover_exit", price_hint=current_price)
    return trade
