"""The worst price reached since a trade's entry (docs/safety/trough_price.md). OBSERVATION ONLY: nothing reads it to decide an entry, an exit, a stop or a take profit.

The mirror of `profit_protect.peak_from_candles`: for a long the lowest price seen, for a short the highest, from the stored previous value, the candles that STARTED at or after the entry (a candle that started
before the entry may have had its extreme before the trade existed) and the live price. It is never better than the entry price, and it only ever moves in the adverse direction."""
from __future__ import annotations

import math


def _valid(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def advance_trough(side: str, trough: float | None, price) -> float | None:
    """`trough` moved to `price` when `price` is worse for the trade (lower for a long, higher for a short); an invalid price changes nothing."""
    if not _valid(price):
        return trough
    if trough is None:
        return price
    return min(trough, price) if side == "long" else max(trough, price)


def is_worse(side: str, a: float, b: float) -> bool:
    return a < b if side == "long" else a > b


def trough_from_candles(side: str, entry: float, opened_ms: int, candles: list, price: float | None, previous: float | None) -> float:
    worst = advance_trough(side, previous, entry) if previous is not None else entry
    for c in candles:
        if c.timestamp < opened_ms:
            continue
        worst = advance_trough(side, worst, c.low if side == "long" else c.high)
    return advance_trough(side, worst, price)
