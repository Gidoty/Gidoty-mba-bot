# The worst price since the entry (trades.trough_price)

Status: built. Observation only. Switch: none (it only records a number). Live effect: none on any order, stop, take profit or entry.

## What it does
Every trade, live and paper, any strategy, now carries `trades.trough_price`: the worst price reached since the entry. For a long that is the lowest price seen, for a short the highest. It is written in `trader._track_peak`, in the same call and the same transaction that writes `peak_price`, from the same inputs: the live price and the lows (long) or highs (short) of the candles that started after the entry. The pure function is `profit_trough.trough_from_candles`; it is a separate module so that the files the exit logic uses are untouched.

Rules the code enforces (each has a test in `tests/test_trough_price.py`):
1. It only moves in the adverse direction. A recovery never raises a long's trough; a fall never lowers a short's.
2. It is never better than the entry price (the first value is the entry price).
3. A candle that started before the entry is never counted. The still-forming candle that started after the entry is.
4. A failure is logged and never stops trade management. The write makes no commit of its own (it joins the cycle's transaction, like `peak_price`).
5. Nothing reads it. A test lists every source file that mentions it: the model, the writer in the trader and `profit_trough.py`, and nothing else.

## Migration (not run by Claude)
`f6c1d8a3b9e2_trade_trough_price`: one nullable `Float` column on `trades`, no default, no backfill. Idempotent and reversible (the downgrade drops the column and the values with it). `create_all()` does not add a column to an existing table, so the migration must run BEFORE the new code starts (the restart gate), the same order as the peak column. The owner runs it.

An old trade that is open when the code arrives has `trough_price` NULL until the first round that manages it; its value is then a bound built from the entry price, the live price and the candles the exchange still returns (up to 200), not the true worst price if the trade is older than that window. A closed trade stays NULL.

## Limits
- Between two rounds the price can go lower (for a long) and come back. The 1h candle lows cover most of that.
- It is a measurement. It is not evidence that any rule built on it makes money, and no rule is built on it.
