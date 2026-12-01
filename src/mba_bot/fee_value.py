"""A commission paid in BNB, valued in USDT at the BNBUSDT price at the time of the fill (docs/safety/bnb_fee_value.md).

The price is the CLOSE of the public BNBUSDT 1 minute candle that contains the fill time: a public market-data call (a client built with no key), one call per minute (cached). It is read only AFTER the fill it
values has been recorded and, on the entry path, after the protective stop rests. It is bounded (BNB_PRICE_TIMEOUT_SECONDS), and when it fails, the candle is missing or the price is not a finite positive
number the commission stays unvalued exactly as before (fee_quote NULL, the asset recorded): the callers learn it from the returned flag and write one journal warning. Nothing here raises into a caller.
The raw amount and asset (`fee_asset`, `fee_asset_amount`) are never changed by this module: a trade with `fee_asset` set and a known `fee_quote` is one whose BNB commission was valued here."""
from __future__ import annotations

import asyncio
import math
import time

from . import exchange

BNB_PAIR = "BNB/USDT"
BNB_ASSET = "BNB"
BNB_PRICE_TIMEOUT_SECONDS = 2.0
MINUTE_MS = 60_000
_FAILED_RETRY_SECONDS = 60.0  # a failed minute is not asked again for this long (a stop, an exit and a record in a row must not each wait for a dead endpoint)
_CACHE_MAX = 512
_cache: dict[int, tuple[float | None, float]] = {}  # candle minute (ms) -> (close or None, when it was stored)

VALUATION_NOTE = "A commission paid in BNB is valued in USDT at the BNBUSDT price at the time of the fill."


async def _fetch_close(minute_ms: int) -> float | None:
    """The close of the public BNBUSDT 1 minute candle that opens at `minute_ms`, or None when that candle is not in the answer. A client with no key is built, used for one call and closed. Raises on a failed call."""
    cls = exchange._EXCHANGE_CLASSES[("binance", "spot")]
    client = cls({"enableRateLimit": True})  # no apiKey, no secret: public market data only
    try:
        rows = await client.fetch_ohlcv(BNB_PAIR, timeframe="1m", since=minute_ms, limit=2)
    finally:
        await client.close()
    for row in rows or []:
        if isinstance(row, (list, tuple)) and len(row) >= 5 and row[0] == minute_ms:
            return row[4]  # the candle's close
    return None


def _usable(price) -> float | None:
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    return p if math.isfinite(p) and p > 0 else None


async def bnb_usdt_price(ts_ms) -> float | None:
    """The BNBUSDT close of the minute containing `ts_ms`, or None (a failed call, a missing candle, a price that is not finite and positive, a bad time). Never raises."""
    try:
        ts = int(ts_ms)
    except (TypeError, ValueError, OverflowError):
        return None
    if ts <= 0:
        return None
    minute = ts - ts % MINUTE_MS
    hit = _cache.get(minute)
    if hit is not None and (hit[0] is not None or time.monotonic() - hit[1] < _FAILED_RETRY_SECONDS):
        return hit[0]
    try:
        price = _usable(await asyncio.wait_for(_fetch_close(minute), BNB_PRICE_TIMEOUT_SECONDS))
    except Exception:  # noqa: BLE001 - a failed price read is a missing price
        price = None
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[minute] = (price, time.monotonic())
    return price


def clear_cache() -> None:  # tests
    _cache.clear()


def _positive(cost) -> float | None:
    try:
        c = float(cost)
    except (TypeError, ValueError):
        return None
    return c if math.isfinite(c) and c > 0 else None


async def value_bnb_entries(fee_entries, *, quote: str | None, base: str | None, ts_ms) -> tuple[list, bool]:
    """(the fee entries with every BNB commission turned into a `quote` commission at the BNBUSDT price of the fill's minute, whether any BNB commission could NOT be valued). Only when the quote is USDT, and
    never for the BNBUSDT symbol itself (there BNB is the base asset and the existing base-currency path values it at the fill price). An entry that cannot be valued is returned as it was, so the caller's
    own check (fee_quote_of) leaves the whole commission unvalued. Zero and junk amounts are passed through untouched."""
    entries = list(fee_entries or [])
    if quote != "USDT" or base == BNB_ASSET:
        return entries, False
    out, unvalued = [], False
    for entry in entries:
        cost = _positive(entry.get("cost")) if isinstance(entry, dict) and entry.get("currency") == BNB_ASSET else None
        if cost is None:
            out.append(entry)
            continue
        price = await bnb_usdt_price(ts_ms)
        if price is None:
            unvalued = True
            out.append(entry)
        else:
            out.append({"currency": quote, "cost": cost * price})
    return out, unvalued
