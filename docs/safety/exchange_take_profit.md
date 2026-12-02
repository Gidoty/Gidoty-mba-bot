# Exchange-held 1R take-profit

Status: built, behind a global setting that defaults OFF, NOT live. Nothing here is proven on Binance. Every item under "Unproven" must be proven on demo (`ops/testnet/check_exchange_take_profit.py`, run by the owner) and approved in writing before the setting is switched on.

## What it does

A new live Futures trade gets, after its stop is placed and confirmed, one more conditional order on the exchange: a `TAKE_PROFIT_MARKET` with `closePosition=true`, no quantity and no `reduceOnly`, `workingType=CONTRACT_PRICE`, triggered at entry plus R (long) or entry minus R (short), where R = |entry - initial stop|, rounded to the tick so it is never reached earlier than planned. The stop keeps `MARK_PRICE`. The bot sends no `reduceOnly` on it. Binance's own answers for finished closePosition orders carry `reduceOnly=true` anyway (seen on demo), so the comparison of a resting target never treats `reduceOnly` as a mismatch; what makes an order wrong is `closePosition` false, the wrong type, side, trigger or working type (`exchange_target.target_mismatches`). A quantity-based reduceOnly order is not the planned target and is replaced. When the target fires the whole position closes at Binance; the bot books the trade once, with reason `take_profit_market` and the fill's own price and fee.

The setting is `EXCHANGE_TAKE_PROFIT` (default false). Nothing else in the live defaults changes. `TAKE_PROFIT_MODE`, `PROFIT_LOCK_R` and the strategy settings are untouched.

## The setting and the polled layer (the refusal table)

Checked at start-up and by the config validator, logged once, never changing a setting.

| `EXCHANGE_TAKE_PROFIT` | `TAKE_PROFIT_MODE` / preset | Result |
|---|---|---|
| off | anything | today's behaviour |
| on | not off, preset `example_five_step` | REFUSED (`polled_five_step_ladder`) |
| on | not off, preset `full_close_1r` | REFUSED (`polled_full_close_1r`) |
| on | not off, any other preset | REFUSED (`polled_layer_on`) |
| on | off | ALLOWED |

Using the target on the live server therefore requires the polled take-profit layer to be switched off (`TAKE_PROFIT_MODE=off`). That is a settings change the owner makes himself, only when the bot is flat and only after the demo results are approved. No script in this repository makes it.

## Rules the code keeps

- Only a NEW entry gets a target. A trade open when the setting is switched on never gets one; the bot never adds a target to an open trade. A trade that owns a target (a stored plan in `trades.target_price`) is validated every round whatever the setting says later. Stored rows govern.
- The stop is confirmed before the target. No target is placed while the stop is missing or unconfirmed. A stop move or the profit lock is never blocked by the target: if Binance refuses the stop for lack of room (-4045) or because of a second closePosition order (-4130), the target is cancelled (read back), the stop is retried, and the target is re-placed with a new id.
- Every round, a healthy open trade that owns a target costs ONE open-orders call (conditional orders) and ONE position read. The recovery loop (15 s) includes these trades. Anything not in order goes to the normal reconcile path, which repairs by deterministic id.
- Ids: `mba` + 24 hex + `g` + sequence. A cancelled or expired id is never reused (the sequence is bumped).
- Any bot order that is neither the trade's current stop nor its target is cancelled on sight and verified by read-back. After every close the bot performs, leftovers are cancelled at once and read back. After an exchange-side or hand close, the recovery loop sweeps the symbol for 10 minutes. A leftover that cannot be cancelled alerts the owner (`leftover_not_cancelled`).
- A target that would trigger at once (price already at or past it, or Binance answers -2021 / -4142) is never left on the book: the position closes through the normal exit path with reason `take_profit_immediate`.
- Placement failure (owner decision, option A): three tries, one per round. Then the trade keeps its stop, the state becomes `take_profit_unavailable`, the owner is alerted, and nothing is closed by force.
- The stop and the target firing in the same round book one close. The stop's label wins. The close is a compare-and-swap with a deterministic exit id; a second attempt changes nothing.
- No order the bot places can open or increase a position: every non-entry order is `closePosition` or `reduceOnly`.
- Re-entry: after a take-profit close the same signal cannot re-enter. A fresh signal needs a candle of the strategy's own timeframe after the one in which the trade was entered. Stop-loss closes are not gated. No migration beyond the four additive columns below.
- The polled take-profit layer skips a trade that owns a target.
- `execute_exit` is unchanged. Its known weakness (the stop is cancelled before the close order; a failed close leaves the position without a stop) stays a separate card.

## Migration (written, NOT run)

`alembic/versions/a7d3c9e1b5f2_trade_exchange_target.py`, revises `f6c1d8a3b9e2`: adds nullable `trades.target_price`, `target_seq`, `target_fails`, `target_state`. Additive and idempotent; the downgrade drops them. The owner runs it at deploy time, before the setting is ever switched on.

## Cost

One extra open-orders call and one position read per account with an open target trade, every 15 seconds. The demo check measures the request count, the used-weight header, latency and failures, and the figures go to the owner before live activation.

## Unproven (must be proven on demo)

1. A stop and a target, both `closePosition`, rest on one position at the same time (the repository journal records a -4130 refusal of a second closePosition stop on 29 November). If this fails the design does not ship.
2. What happens to the other order when one fills.
3. Whether a `closePosition` order survives a closed position and what it does to a newly opened one.
4. The conditional order limit per symbol and its error (-4045).
5. How `CONTRACT_PRICE` behaves on a sudden spike or an unusual single trade (a script cannot force one).
6. The rate-limit weight, request frequency, failures and recovery performance of the extra call.
7. That ccxt's `takeProfitPrice` mapping matches what Binance accepts (the request fields are asserted by a test; acceptance is not).
