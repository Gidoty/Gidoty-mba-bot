# Take-profit and profit-protection layer (TP1 to TP5), Futures first. Ships OFF.

Status: design and findings first, code second (this note is the first commit of the branch). Base: `main` at `da8332c` (#128 and #129 merged). Everything below was read from the code on that commit, not from memory. Where a claim could not be checked from code or from a journal line, it says so.

This layer is not an entry strategy. It never opens a position and it does not touch the EMA, Donchian or RSI entry rules.

## Part 0. What exists today

### (a) Inventory and what can be reused

| Piece on `main` | What it does (verified in code) | Reuse |
|---|---|---|
| `profit_protect.py` | `is_better`, `advance_peak`, `peak_from_candles`, `cost_buffer` (both fees at the account's fee bps, the assumed round-trip slippage, funding paid so far per unit). Pure. | Yes: the cost buffer is the "breakeven plus cost" level. |
| `trades.peak_price`, `trades.initial_stop_price`, `trader._track_peak` | Best price since entry from the live price and from candle highs and lows after the entry, including the forming candle; refreshed every round on every path. Observation only. | Yes: "reached" is judged on it. |
| `profit_lock.py` and `trader._live_profit_lock` (PR #100) | One level. Once the best price is `PROFIT_LOCK_R` x R beyond the entry (clamped 0.25 to 50), the stop is moved to the entry plus the cost buffer through `lifecycle.move_stop`. In the default mode (`PROFIT_LOCK_EVERY_ROUND=false`) the best price is taken from CLOSED candles only. If the price is already at or through the level, the trade is exited at the market through `execute_exit` with reason `profit_lock`. **OFF by default (`PROFIT_LOCK_R=0`).** | Reused, not duplicated: the TP layer calls the same `move_stop`, the same cost buffer (`_live_cost_buffer`) and the same "better stop wins" rule. The lock stays as it is. |
| Give-back alert (`trader._giveback_alert`, PR #99) | One owner alert per trade when the profit at the best price has been given back by a fraction. Alert only. OFF by default. | Left alone. Its numbers feed the report. |
| `lifecycle.move_stop` with the #128 fix | Places the NEW stop first, reads it back resting, records it, then cancels the old one. Favourable direction only, never on the wrong side of the price, back-off 5, 15, 30 minutes per trade after a failure, one customer message per 6 hours. When Binance refuses a second `closePosition` stop (code -4130) it falls back to a `reduceOnly` stop sized from the position read from the exchange. | Reused for every stop action of the layer. One small, backward-compatible addition is needed (see Part 2): a same-level replacement, used only to re-size a `reduceOnly` stop. |
| `donchian_trail.py` and `trader._live_donchian_*` | Closed-candle trailing level for Donchian trades, moved with `move_stop`. | Stays. The better stop wins. |
| RSI exits (`rsi_mr.exit_check`) | Profit target of `target_atr` x ATR, RSI back to 50, time stop, judged on closed candles, exit through `execute_exit`. | Stays. For an RSI trade the TP layer is a second, independent exit; whichever comes first wins and the other stands down (Part 2). |
| `lifecycle.execute_exit` | The only path that closes live exposure: claims the trade (`open` to `closing`), cancels the stop, reads the position, sends a `reduceOnly` market order with a deterministic client id, records the exit from the exchange's own fills. | Reused for a FULL close (the last level, or a level that must close everything). A partial close needs a new, smaller function that does not change the trade's status. |
| `lifecycle._finalize`, `venue.realized_exit`, `read_funding` | On Futures the final record reads all exit-side fills since the entry (newest first, capped at the trade's quantity), the fees of those fills, and the whole funding of the trade. | Important: partial closes are already inside these totals. `trade.quantity` stays the ORIGINAL quantity, and the trade's gross, fee and funding totals remain correct. Per-part figures are kept in new rows (Part 2). |
| `ema_exits.py` (PR #84) | EMA take profit, trail and break-even in the EMA path only, closed-candle. **Not on main. Conflicts with main. Not approved.** | Not reused. It covers one strategy; this layer covers all three. If #84 is ever approved it must be re-examined for overlap. |
| Staged lock, time stop, give-back v2, net P&L parts of the same series | The net P&L part is merged (`net_pnl.md`, funding and fees per trade). The staged lock and time stop are **not** merged. | Net P&L reused. |
| Partial-profit design (PR #95, `docs/partial-profit-design`) | Design only; judged high risk for the single-slot design. Its concerns are listed below and each one has an answer in Part 2. | Used as the checklist of what can go wrong. Not code. |

### (b) Why profitable positions return to breakeven or a loss

Each candidate was checked against the code.

| # | Candidate | Verdict | Reason |
|---|---|---|---|
| 1 | The profit lock evaluates only on a closed 1h candle | **Yes, in its default mode.** | `_lock_peak` uses `peak_from_candles` over closed candles only unless `PROFIT_LOCK_EVERY_ROUND=true`. With the default 1h timeframe the lock can act only after a candle closes. A move that goes up and comes back inside one hour is invisible to it. Every-round mode exists on main but its comment says it was not simulated. |
| 2 | It starts only at 1 R | **Partly.** | The activation is `PROFIT_LOCK_R`, clamped 0.25 to 50, so a lower value is possible. The documented owner value is 1. Below the activation nothing is protected. For a profit of about 2 USD on a small position, 1 R is often not reached. |
| 3 | It is a bot-run market exit, not a resting order | **Mostly no, with one exception.** | `profit_lock.decide` returns `move` in the normal case, and `move_stop` places a RESTING stop. The market exit happens only when the price is already at or through the lock level. So the lock, once it acts, is a resting stop. The statement is correct for the case "price has already fallen back". |
| 4 | The resting stop stays at the initial stop until the lock acts | **Yes.** | `stop_loss_price` is only changed by `move_stop` (lock, Donchian trail). For EMA and RSI trades nothing else moves it. |
| 5 | The stop-move failure (-4130, about 74 failed moves on the 27 Nov XRP trade) | **Yes as a cause on that trade; fixed in #128, merged, not deployed.** | Before #128 every failed move was retried every round (about every 5 minutes), which is consistent with 74 failures over about 6 hours. The journal itself was not given to me, so the count is the owner's. After #128 the move falls back to `reduceOnly` and a failure waits 5, 15, then 30 minutes. Until it is deployed the old behaviour is live. |
| 6 | There is no take profit at all | **Yes for EMA and Donchian. No for RSI.** | EMA has no profit target on main (#84 is not merged). Donchian exits on a channel break or the trailing stop. An RSI trade has a profit target (`target_atr` x ATR) judged on closed candles. |
| 7 | The EMA crossover exit lags | **Yes.** | The EMA signal uses closed candles only (`_ema_signal_candles`) and the exit is the OPPOSITE crossover, which by construction comes after much of the move has been given back. |
| 8 | The lock may not be on at all | **Cannot tell from the code.** | `PROFIT_LOCK_R` defaults to 0. Whether it is set in the running environment is not visible in the repository. If it is 0, candidates 1 to 4 are moot because the lock never acts. The owner can check one environment line. |
| 9 | Polling (a round every `POLL_INTERVAL_SECONDS`, default 300) | **Yes, as a contributing factor.** | The bot looks at a trade about every 5 minutes. A spike and return inside 5 minutes is seen only through the best price (`peak_price`), never acted on. |

What is NOT shown by the code: the exact reason for any one trade. The peak, the stop moves and the exit reason of the XRP trade would be needed (the new report in Part 4 prints them).

### (c) Existing risks the layer must live with

* **Three live paths** manage an open trade: the single-slot path in `process_account` (about line 196 of `trader.py`), `_process_live_multi` (LIVE_MULTI_POSITION, up to 3 slots) and `_process_multi_live` (recovery, several live trades on one account). EMA, Donchian and RSI trades go through each. The layer is one function called from each of them in the same place, after the strategy's own management.
* **The reconciler.** `reconcile_trade` on Futures compares only the SIDE of the position with the trade, not its size, so a smaller position after a partial is not an incident. It cancels every bot-prefixed order that is not the current stop (`_cleanup_stale`, `_clear_leftover_orders`). That is why resting take-profit orders (option C below) would need changes in two places.
* **`trade.quantity` is read as the original quantity** in sizing and in the final fill lookup. It is left untouched for live trades.
* **Stop kind alternates.** After #128 a moved stop is often a `reduceOnly` stop sized from the position at that moment (the second `closePosition` stop is refused with -4130). A `reduceOnly` stop does not shrink by itself when the position shrinks. This is the concrete form of the #95 concern and is handled in Part 2.
* **Paper trades** carry no exchange state: three separate close sites compute their P&L from `trade.quantity`.
* **Demo trades** (`is_demo`) use the real order path against Binance Demo Trading; they are the place to prove the order sequence before any live account.

## Part 1. Design

### Scope

Futures only in this card. **Excluded: Spot.** On Spot the protective stop locks the held quantity, so a partial sell cannot be placed while the stop rests, and cancelling the stop first leaves the position unprotected between two calls. The layer does nothing on a Spot trade (in observe mode it logs `spot_excluded`).

### Levels

Up to five levels. Each level has:

* a target, either `r` (a multiple of the initial risk R = |entry - initial_stop_price|) or `pct` (percent of the entry price);
* `close_pct`: percent of the ORIGINAL position to close at that level (0 allowed: a protection-only level);
* `stop_action` after it: `none`, `breakeven` (entry plus the estimated round-trip cost buffer: both fees at the account's real tier, the assumed slippage, funding paid so far), `previous_level` (the previous level's target price, or the breakeven level for level 1), or `trail` (see below).

The last level closes whatever remains (its `close_pct` is ignored and shown as "rest").

Validation (`take_profit.validate_config`, refuses the whole config and keeps the old one, never half-applies): 1 to 5 levels; targets strictly increasing; every target within bounds (R: 0.1 to 50; percent: 0.1 to 200); every `close_pct` within 0 to 100; the closed percentages of all levels except the last sum to at most 100; `trail_atr` within 0.5 to 20; `trail_floor_r` within 0 to 10; unknown keys refused; numbers must be finite. Settings are stored per account (table `take_profit_settings`, JSON text, no row means the global default preset), so they can be shown to the customer later. The global master switch is `TAKE_PROFIT_MODE`.

Provisional presets, **untuned**, example only, chosen for readability and not from any result:

| preset | levels |
|---|---|
| `example_five_step` | 1R 30% breakeven, 2R 25% previous level, 3R 20% previous level, 4R 15% previous level, 5R rest |
| `example_three_step` | 1R 40% breakeven, 2R 30% previous level, 3R rest with trail |
| `example_two_step` | 1.5R 50% breakeven, 3R rest (previous level) |
| `full_close_1r` | 1R rest, no stop action: one level that closes the whole position at 1R |
| `example_protect_only` | 1R 0% breakeven, 2R 0% previous level, 3R 0% trail, and a last level at 50R (the largest allowed, never reached in practice): no partial close, stops only |

**`full_close_1r`, in plain words.** One level at 1R (the distance from the entry to the stop the trade started with). When the price reaches it, the bot closes the whole remaining position with its normal exit (`execute_exit`, reason `take_profit`: the resting stop is cancelled first, then a reduce-only market order closes what the exchange still holds), and the strategy then waits for its next signal. It sells no part earlier and moves no stop on the way. It is not the default: the default preset stays `example_five_step` and nothing switches to `full_close_1r` by itself. The owner chooses it by setting `TAKE_PROFIT_PRESET=full_close_1r` (or an account's own config) in his own settings and restarting. The layer looks about once per poll round, so a price that touches 1R and falls back between two rounds is not closed (see the recommendation under "Execution: A, B or C", which names this limit). Read the audit in the pull request before using it with real money.

### Modes

`TAKE_PROFIT_MODE` (`off` by default; anything unrecognised means `off`) and a separate `TAKE_PROFIT_LIVE_ENABLED` (default false). What happens on a trade depends on the mode and on the trade's kind (PAPER, DEMO or LIVE):

| mode | PAPER trade | DEMO trade | LIVE trade |
|---|---|---|---|
| `off` | nothing | nothing | nothing |
| `observe` | journal only | journal only | journal only |
| `paper` | executes | executes | journal only |
| `live` | executes | executes | executes only if `TAKE_PROFIT_LIVE_ENABLED` is true, otherwise journal only |

"Journal only" writes one line per level and trade (at most once per 24 hours) stating what the layer would have done and why. It sends no order and moves no stop; the only exchange reads are the ones the profit lock already makes (the account's fee tier and funding, cached), and only after the first level has been reached. There are two independent gates: the decision function `take_profit.mode_for(settings, kind)` and a second check at the entrance of every function that can send an order or move a stop (`assert_may_execute`). Each cell of the table has a test; the tests for a LIVE trade in `off`, `observe` and `paper` assert that the fake exchange received no order and no stop call at all.

### Profit protection

* After level 1 (when its action is `breakeven`) the stop goes to entry plus the cost buffer. After later levels it is ratcheted to the previous level's target or to a trailing level.
* **Trail:** once a level whose action is `trail` has been reached, the stop is ratcheted every round from then on (not once): level = best price minus `max(trail_atr x ATR, trail_floor_r x R)` for a long (plus for a short). The floor keeps the stop from being placed inside normal noise. It only moves in the favourable direction and it goes through `move_stop`, so "the better stop wins" with the profit lock and the Donchian trail.
* A protective stop rests at the exchange for the whole remaining position at all times: `move_stop` places and verifies the new stop before the old one is cancelled. A stop level that is at or through the current price cannot be placed and is skipped with the reason `price_through_level` (the position keeps its existing stop; closing it is the job of the profit lock or the strategy's own exit, not of this layer).

### Execution: A, B or C

| | A. Bot-run market `reduceOnly`, closed candle | B. Bot-run market `reduceOnly`, every round, against the latest price | C. Resting `reduceOnly` limit orders at the targets |
|---|---|---|---|
| If the bot is down | Nothing happens until it is back and a candle has closed. | Nothing happens until it is back. The resting stop protects what is left. | The orders fill at the exchange even if the bot is down. The stop is not moved until the bot returns. |
| Detection delay | Up to the candle length (1h). | Up to the round (5 minutes); a wick between rounds is seen through `peak_price`. | None. |
| Interaction with the resting `closePosition` stop and -4130 | None: a market `reduceOnly` order is not a stop order. | Same as A. | Limit orders are not stop orders, so they are not subject to -4130, but up to five `reduceOnly` orders rest next to the stop. `_cleanup_stale`, `_clear_leftover_orders` and `list_open_bot_orders` would cancel them as strangers unless changed in three places. |
| Cost | Taker. | Taker. | Maker on a fill (cheaper). |
| Failure modes | Gives back everything inside a candle. | A fast reversal inside a round is missed; a late fill can be at a worse price than the target. | Price touches the target and reverses without filling; partial fills; orders must be placed at entry, so the entry path changes; orders must be re-planned after a hand change; the exchange limit on open orders; stale orders after a crash. |
| Code touched | Management layer only. | Management layer only. | Entry path, reconciler, cleanup, close path. |

**Recommendation and implementation: B.** It keeps the change inside the management layer, adds no new kind of resting order to reconcile, and uses the order path that is already idempotent and tested. What it does not do, and the note says so plainly: it does not capture a touch between two rounds, and it does not act while the bot is down. The mitigation is the stop action: as soon as TP1 is taken, a resting stop sits at breakeven plus costs, which protects the rest while the bot is down. To reduce the "reached but not secured" case a level also triggers when the best price has reached its target and the current price is still beyond the entry plus the cost buffer (marked `late` in the row, filled at the market price of that moment, never below the buffer). C is the natural next step if paper results show many touches that B missed; it is not built here.

### Re-entry

The layer never opens a position. After a full close the normal strategy path may produce a fresh signal with all its existing guards. No automatic re-entry is added. **Option, default off, not built without the owner's word:** after a take-profit exit send the customer (or the owner) a message asking to confirm a re-entry, and open nothing until the confirmation arrives.

## Part 2. State and execution safety

### Persisted state

New table `trade_tp_levels` (one row per trade and level, unique on `(trade_id, level)`), created by an Alembic migration that **is not run by this branch**:

`id`, `trade_id`, `level` (1 to 5), `target_kind`, `target_value`, `target_price`, `close_pct`, `stop_action`, `planned_qty`, `state` (`pending`, `sent`, `filled`, `failed`, `skipped`, `merged`), `reason` (short code), `attempts`, `client_order_id`, `order_id`, `filled_qty`, `avg_price`, `fee_quote`, `fee_asset`, `funding_alloc`, `gross_pnl`, `net_pnl`, `late` (bool), `stop_state` (`none_needed`, `pending`, `done`, `failed`), `stop_price`, `created_at`, `updated_at`.

A second new table `take_profit_settings` (`account_id`, `config` JSON text, `updated_at`) holds an account's own levels; no row means the global default preset. **No existing table gets a new column**, so the code is safe to deploy before the migration is run while the mode is `off`, and with the tables missing the layer does nothing in any mode and says so in the journal. A PAPER trade's quantity is reduced by each partial and its final result adds the realised partials (read from the rows).

Rows for all levels are written (with their planned quantities after the minimum rules) before the first order of the trade. A row is moved to `sent` and committed BEFORE its order is sent.

### One order per level

* The client order id is a pure function of `(trade, level, attempt)`: `mba<24 hex>t<level><attempt>`.
* A level whose row is `sent` is never sent again. The next round reads the order by its client id and the position from the exchange and decides: filled (record it), still open (wait), or not found with the position unchanged (the order was never placed: the row goes back to `pending` with `attempts + 1`, a fresh id).
* A rejected order (-2022 reduceOnly rejected, margin, rate limit and so on) is a definite failure: the stop stays, the customer is told once per state, the retry waits 5, 15, 30 minutes (same schedule as the stop moves), and after three attempts the level is `failed`. Its quantity is merged into the next level; the level's stop action still runs because the price did reach the level.
* A timeout or an unknown outcome is NOT a failure: nothing is retried before the order and the position have been read back.

### Quantities come from the exchange

The quantity of a partial is `min(planned, expected remaining, position on the exchange)`. Expected remaining is the original quantity minus the filled rows. If the exchange position is larger than the bot expects (the customer added to it) the layer stands down for that trade and alerts once; the bot never touches units it did not open. If it is smaller (closed by hand), the layer reconciles to the exchange figure, alerts once, and never closes more than the position. An unreadable position is never read as flat: the round is skipped.

### Records

Each filled row stores quantity, average price, fee and fee asset (from the order's own fills; NULL when not exactly known, never guessed), the funding allocated to the part, the gross and the realised net result. Funding is allocated by time: between two take-profit events the open quantity is constant, so the funding that accrued since the previous event is split between the part closed and the part that remains in proportion to quantity; the final close takes the remainder. The trade's totals (gross, fees, funding) stay the exchange-read totals of `_finalize`; a check function and a test assert that the parts plus the final remainder equal them (to the cent).

### The fill price of a partial (fix after a live report)

A market order can be answered with an average price of 0 before the fill is reported. The layer therefore never trusts the first response for a price. Order of trust: (1) the response, only when its average is above 0; (2) the order read back by its deterministic client id (`mba<trade>t<level><attempt>`: average price, executed quantity, commission); (3) the account's own fills of that order id (volume weighted price, commission). The entry price is never used in place of a fill price. The commission is stored in `fee_quote` when every fill commission is in an asset the bot can value; a commission in another asset (for example BNB) is recorded in `fee_asset` and `fee_quote` stays empty, by design, because the bot does not invent an exchange rate.

If none of the three gives a price, the part is stored as filled (the exchange did close that quantity, and the stop move proceeds) with `avg_price`, `gross_pnl` and `net_pnl` NULL and `reason = fill_price_unknown`. One owner alert is sent per trade and level (trade shown by its last four characters). The report prints `price unknown` for such a part and the parts check says it cannot run; no zero is added to any total, and the remainder row's gross stays NULL when an earlier part is unknown.

Trade-level numbers are not affected by this row: `trades.pnl` and `trades.exit_fee_quote` come from the exchange's exit-side fills since the opening (the partial's fill included, once, capped at the original quantity), not from these rows. A test proves it: a partial followed by a stop-out gives a trade result equal to the partial's gross plus the remainder's gross, and the exit fee equals the partial's commission. An empty `exit fee` on a trade closed by an exit that paid its commission in an unvalued asset is expected, and the asset is then in `fee_asset`; it is a gap only when `fee_asset` is empty too.

Existing rows written before the fix may hold the entry price. `ops/reports/take_profit_repair_report.py` (read only) lists them; no data fix is built.

### Stops and the `reduceOnly` stop

If the stop that rests is a `closePosition` stop, a partial close needs no change: Binance sizes it to what is left. If it is a `reduceOnly` stop (the #128 fallback), it is sized from the old position and does not shrink. The layer therefore replaces it BEFORE the partial close: a new stop at the same level is placed (the venue tries `closePosition` first, which Binance accepts once no other `closePosition` stop rests), read back, recorded, and only then is the old one cancelled (`move_stop` with `allow_same_level`, the same order-then-cancel sequence). **If the replacement fails, the partial close is not sent** (protection first), the customer is told once, and the layer waits out the back-off. If the new stop is still `reduceOnly`, it is replaced again after the partial, for the remaining quantity. What Binance does with an oversized `reduceOnly` stop at trigger time is **UNVERIFIED** (the #95 note said the same); the owner-run Demo script measures it.

### Gaps and several levels in one round

Levels run in order, one at a time, each confirmed (order read back, row written) before the next is considered. If one fails or is unconfirmed the loop stops for this round.

### Other exits

Every full close goes through `execute_exit`, which claims the trade atomically (`open` to `closing`). The layer re-reads the trade status before every action and stands down when it is not `open` and protected. A partial close that finds the trade already `closing` records its fill if one happened and does nothing more. When a trade is finalised, every row that is not terminal is marked `skipped` with the reason `trade_closed`. The kill switch, the daily loss limit, the channel exit, the EMA crossover exit, the profit lock and a manual close all end in `execute_exit` or in an exchange-side stop, so exactly one of them wins; the layer's rows only record the outcome. The layer is not gated by the kill switch (a partial close reduces risk), but it never runs on a trade that is not `open` and protected.

### Errors

-2022, -4130, -1021 (timestamp), -2019 or margin errors, network errors, rate limits and rejected orders are all handled the same way: the existing stop stays, a single customer alert per state (`protection_guard.should_alert`), the back-off above, and a journal line with the sanitised error class and Binance code. Nothing is left unprotected.

## Part 3. Exchange minimums

The minimum quantity, step, and minimum notional are constraints, never an input from the balance.

1. Each level's quantity is `floor_to_step(original x close_pct / 100)`.
2. If a level's quantity is below the minimum quantity, or its notional (quantity x target price) is below the minimum notional, it is **merged into the next level** (`state = merged`, reason `below_minimum`). The last level never merges forward.
3. At execution, if what would remain after the close is below the minimum quantity or notional, the layer **closes the whole position at that level** through `execute_exit` instead (reason `remainder_below_minimum`), and the later levels are marked `skipped` (`position_closed`).
4. Nothing is forced: a partial that cannot be placed is recorded with its reason and the trade carries on with its stop.

## Part 4. Tests, simulation, paper

* Unit and fake-exchange tests for every rule above, restart in the middle of a sequence, duplicate prevention, partial fills, rejected orders, a gap through several levels, a failing stop update, a hand-changed position, all four modes and all three trade kinds. Counts are in the PR.
* `ops/testnet/check_take_profit.py`: owner-run, hidden-prompt Demo Trading keys, sandbox only, one minimum position: partial `reduceOnly` close, stop resize (including what Binance does with an oversized `reduceOnly` stop), duplicate attempt, cleanup.
* Historical simulation: done in a private repository, never in this one. Nothing from it appears here (no figures, no hashes, no results).
* Paper run: after the owner has merged and deployed with everything OFF, he sets `TAKE_PROFIT_MODE=paper` for PAPER accounts. `ops/reports/take_profit_report.py` (read only) prints each level hit, each partial, the remaining size, the stop moves and the net result.

## What is OFF by default

`TAKE_PROFIT_MODE=off`, `TAKE_PROFIT_LIVE_ENABLED=false`, no per-account config. With these values no code of the layer sends anything for any account. The two new database tables are inert until the owner runs the migration (`c5e8a2f4b7d1`, after a backup, restart gate first). The mode must not be switched on before it has run.
