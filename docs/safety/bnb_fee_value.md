# A commission paid in BNB, valued in USDT

Status: built. Changes no trade decision, adds no database column, needs no migration, no deploy step beyond the normal backend deploy.

## What it does
When the account pays its commission in BNB, the bot values that commission in USDT at the BNBUSDT price at the time of the fill, so the trade has a known fee and a known net result. Before this, such a trade kept `entry_fee_quote` / `exit_fee_quote` NULL, `fee_asset` set, and its net result unknown (about 4.5 bps of cost on a 44 USDT fill, 0.04 to 0.06 R per trade, was missing from every report).

## The rule (one code path for every account)
- Price source: the CLOSE of the public BNBUSDT 1 minute candle that contains the fill time. A public market-data call with a client built without a key (`fee_value._fetch_close`), one call per minute, cached per minute (`fee_value.bnb_usdt_price`). The call is cut off after 2 seconds.
- Valued: only a BNB commission on a symbol quoted in USDT. For the BNBUSDT symbol BNB is the base asset: the existing base-currency path (commission times the fill price) is unchanged and no candle is read. A commission in any other asset stays unvalued, as before.
- Mixed commissions (BNB plus USDT on one fill) add up. Each fill is valued at the minute of its own time.
- Not valued, exactly as before (fee NULL, asset recorded as paid): the call fails or times out, the candle is not in the answer, the price is not finite and positive, or the fill has no usable time. One journal warning per trade names it by the first 8 characters of its id.
- Raw amounts are kept: `fee_asset` and `fee_asset_amount` stay as paid (the BNB amount, entry and exit each counted once). A trade with a `fee_asset` set and a known fee is one whose BNB commission was valued by this rule. No marker was added to the database.

## Where it runs, and what it can never delay
It is one helper (`fee_value.value_bnb_entries`) inside the two fill readers that already existed (`venue.order_fills`, `venue.fills_fee_quote`). Entry fills (`lifecycle._entry_fill`), exit and close fills (`lifecycle._fee_from_fills`) and take-profit fills (`take_profit_run._resolve_fill`) use those readers, so none has its own copy.
- Entry: the read runs inside `_record_entry_fill`, which runs after the protective stop rests (test: the order of the exchange calls).
- Exit and close: the position is already closed when fees are read. A failed price read leaves the fee unvalued and the close is recorded as before.
- Take-profit partial: the fill is recorded first; a BNB commission adds at most one bounded price read (2 seconds, once per minute, only when a BNB commission is present) before the stop for the remainder is replaced, and the resting stop stays in place meanwhile.
- A failed price read never raises into a caller.

## Reports
Where a net result is shown, a trade whose only unvalued asset was BNB and which is now valued counts as net-known (the reports already count a trade as net-known when both fee numbers are present). The report texts say how it is valued: "A commission paid in BNB is valued in USDT at the BNBUSDT price at the time of the fill." (the funding note of the results report, the daily summary when a valued BNB commission is in it, and the statement CSV note of such a trade).

## Old trades
Not backfilled in the database. `ops/report_fees_from_history.py` is a read-only, owner-run script: it takes the Binance Futures trade-history CSV the owner exports, plus a BNBUSDT 1 minute candle CSV (`--candles`, a time column and a close column) or a price column in the trades CSV (`--price-column`), and prints each fill's fee in USDT with the same rule. No key, no network, nothing written.

## Limits
- Not run against Binance: the candle row shape is ccxt's unified `[time, open, high, low, close, volume]`.
- A candle that is still open when it is read (a fill in the current minute) gives its latest close so far.
- A failed minute is not asked again for 60 seconds, so a fill read inside that window stays unvalued and a later read of the same trade (the close) can still value it.
