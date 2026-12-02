"""Display figures for an open trade that has already closed part of itself at a take-profit level.

DISPLAY ONLY: this module reads trades and trade_tp_levels rows and returns numbers for the Home and Positions pages. It places no order, moves no stop and writes nothing.

LIVE and DEMO trades: trades.quantity is the ORIGINAL size. The part still open is the original minus the filled_qty of this trade's rows in state filled, the same arithmetic take_profit_run uses to decide
what is left to close (take_profit_run._expected_remaining, called here and not copied).
PAPER trades: the take-profit layer LOWERS trades.quantity at every part it closes (take_profit_run, paper path: `trade.quantity = qty - part`), so the column already is the part still open and subtracting the
filled rows again would count them twice. For a paper trade the open part is the column, the closed part is the sum of the filled rows and the original is their sum. Money before fees, the convention of the pages:
  banked      = sum over filled rows of filled_qty x (avg_price - entry) x direction
  unrealised  = remaining x (price - entry) x direction
  total       = banked + unrealised
  if stopped  = banked + remaining x (stop - entry) x direction
A trade with no filled row gets None for every new field, so the pages show exactly the numbers they showed before.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import TP_FILLED, Trade, TradeTpLevel
from .take_profit_run import _expected_remaining


@dataclass(frozen=True)
class PartialFigures:
    original_quantity: float
    closed_quantity: float
    remaining_quantity: float
    banked_pnl: float
    pnl_if_stopped: float | None
    unrealized_pnl: float | None = None  # the open part only; None without a price
    total_pnl: float | None = None  # banked + unrealised; None without a price


def _direction(trade: Trade) -> int:
    return 1 if trade.side == "long" else -1


def partial_figures(trade: Trade, rows: list[TradeTpLevel], price: float | None = None) -> PartialFigures | None:
    """None when no level of the trade has filled any quantity (the pages then keep today's numbers)."""
    filled = [r for r in rows if r.state == TP_FILLED and (r.filled_qty or 0.0) > 0.0]
    if not filled:
        return None
    sign = _direction(trade)
    closed = sum(r.filled_qty for r in filled)
    if trade.is_paper:
        remaining = max(trade.quantity, 0.0)  # already lowered by every part closed
        original = remaining + closed
    else:
        remaining = _expected_remaining(trade, rows)
        original = trade.quantity
    banked = sum(r.filled_qty * (r.avg_price - trade.entry_price) * sign for r in filled if r.avg_price is not None)
    stopped = banked + remaining * (trade.stop_loss_price - trade.entry_price) * sign if trade.stop_loss_price is not None else None
    unrealised = remaining * (price - trade.entry_price) * sign if price is not None else None
    return PartialFigures(
        original_quantity=original,
        closed_quantity=max(original - remaining, 0.0),
        remaining_quantity=remaining,
        banked_pnl=banked,
        pnl_if_stopped=stopped,
        unrealized_pnl=unrealised,
        total_pnl=None if unrealised is None else banked + unrealised,
    )


def figures_for_trades(session: Session, trades: list[Trade], prices: dict[str, float | None] | None = None) -> dict[str, PartialFigures]:
    """One query for all the given trades. Keyed by trade id; a trade with nothing closed is absent."""
    ids = [str(t.id) for t in trades]
    if not ids:
        return {}
    by_trade: dict[str, list[TradeTpLevel]] = {}
    for r in session.execute(select(TradeTpLevel).where(TradeTpLevel.trade_id.in_(ids)).order_by(TradeTpLevel.level)).scalars():
        by_trade.setdefault(str(r.trade_id), []).append(r)
    out: dict[str, PartialFigures] = {}
    for t in trades:
        fig = partial_figures(t, by_trade.get(str(t.id), []), (prices or {}).get(str(t.id)))
        if fig is not None:
            out[str(t.id)] = fig
    return out
