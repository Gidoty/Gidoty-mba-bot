# The entry price from the exchange's own fills

Status: built. No switch: one code path for every account. Changes what is RECORDED about an entry; no order, stop, take profit or entry decision changes, and no resting stop is moved.

## Why
Comparing the owner's Binance history with the bot's rows showed entry prices that were not the exchange's: a BNB long stored at 562.06 against a Binance average fill of 562.40, a BNB short stored at 552.88 against 552.77 (two fills at the same price), XRP longs and shorts a few hundredths of a percent apart. The trade row is created with the SIGNAL price (`open_live_trade`), and `_after_entry` replaced it with the order response's average only when the response carried one. Nothing ever read the fills back, so when the response had no usable average the signal price stayed for good.

## What happens now
1. `_after_entry` records the entry as before (provisional: the response's average if it has one, else the signal price) and places the protective stop. No trade-history read sits in front of the stop.
2. Once the stop rests and the trade is `open`/`protected`, `_record_entry_fill` reads the account's fills of the entry ORDER (`venue.order_fills`: user trades filtered by the order id), takes their volume weighted price as `entry_price`, and records the commission from the same fills: `entry_fee_quote` when every commission is convertible to the quote currency, otherwise the response's commission, and `fee_asset` / `fee_asset_amount` for a commission in an asset the bot does not value (BNB), as paid. The customer's "Entered" message is sent after this, so it shows the exchange's price.
3. Order of preference: the fills (they must cover the filled quantity), then the order response's average, then the signal price. If the fills are not visible yet the read is repeated ONCE after 0.5 seconds. When the response's average is used, one journal warning says so. When the signal price is the only source, one journal warning says so with the trade id (first 8 characters): `trade 1a2b3c4d: the entry price is the SIGNAL price: neither the exchange's fills nor the order's average were available`. A journal line `trade <id8>: entry price <p> source=<fills|response|signal> signal=<p>` is written every time, so the slippage of every entry can be read from the journal.
4. A trade that is closed before this record was made in this process (a restart in between, a trade opened before this change, an emergency close right after the entry) reads its entry fills once at the close, in `_finalize`, and its result is computed from that price.
5. A failing or empty read never stops anything: the trade stays open and protected with the provisional price.

## What this does to R and the stops
`stop_loss_price` and `initial_stop_price` are prices that rest at the exchange; they are NOT moved. R (the distance from the entry to the initial stop) becomes the distance really taken. Everything that reads `trade.entry_price` afterwards uses the stored fill: R, the profit-lock threshold and its cost buffer, the take-profit levels (planned from the stored entry at the first round that manages the trade), the give-back figures, the result of the trade (`_pnl`) and the Positions page. For a long whose fill is above the signal, R is larger than planned; the stop distance in percent of the price is unchanged.

## Limits
- The fills are the exchange's record of the entry ORDER; two fills at the same price give that price. Nothing here can show why the signal and the fill differ.
- The read happens after the stop rests, so for a moment the row holds the provisional price. A round that runs in between would see it; in practice the record is made in the same cycle, before it ends.
- A restart between the entry and the record leaves the provisional price until the close, where it is read once (point 4).
