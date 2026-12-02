# Resting take-profit order at 1R: design

Status: DESIGN ONLY. No code, no setting, no test and no deploy comes with this document. The owner approves it in writing first. Only then does the reviewer write the implementation card.

Goal (owner decision, 2 Dec 2026): when a trade opens and its protective stop is confirmed, the bot also places one reduce-only LIMIT order at entry plus 1R (long) or entry minus 1R (short) for the whole position. R is `take_profit.risk_distance(entry, initial_stop)`, that is `|entry - initial_stop|`. Binance fills it when the market reaches it. When it fills, the trade is closed, the stop is cancelled and the strategy waits for its next signal. The same code path serves every account. There is no owner-specific flag. The setting defaults to OFF and the owner edits it himself.

## How to read the evidence tags

- **code**: verified by reading this repository at the cited file and line (origin/main when this document was written).
- **documented**: stated in a Binance page linked in the section "Binance sources".
- **must be proven on demo**: not stated in any Binance page found, or the page is ambiguous. The demo script in item 9 decides it before any live use.
- **not verified**: a secondary source or memory only. Treat it as unknown.

Line numbers drift. The implementation card must re-read each line before relying on it.

## Binance sources

- S1 New Order (USDT-M): https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api
- S2 New Algo Order (conditional orders): https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order
- S3 Error codes: https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code
- S4 Failed futures orders FAQ (reduce-only rejection and priority): https://www.binance.com/en/support/faq/detail/360039707291
- S5 Order types FAQ: https://www.binance.com/en/support/faq/360033779452
- S6 Fee FAQ (maker and taker): https://www.binance.com/support/faq/360033544231

---

## 1. Order type and parameters

**Chosen type: a plain LIMIT order, `reduceOnly=true`, `timeInForce=GTC`, on the regular order endpoint.**

| Statement | Tag |
|---|---|
| A LIMIT order with `reduceOnly=true` is accepted in One-way Mode and cannot be sent in Hedge Mode. `reduceOnly` cannot be combined with `closePosition=true`. | documented (S1) |
| The bot refuses Hedge Mode for every account, so `reduceOnly` is always legal here. | code: `exchange.py` 323 to 328 (`UnsupportedAccountMode`) |
| `timeInForce=GTC` keeps the order resting until it fills or is cancelled. | documented (S1) |
| Price must sit on the tick, quantity on the step, and the order must pass the minimum notional. A reduce-only order is, to our reading, exempt from the minimum notional check. | tick and step: documented (S1). Notional exemption: must be proven on demo |
| The existing stop is placed as a conditional market order through the Algo Order path with `closePosition=True`, `workingType=MARK_PRICE`, and a fallback to `reduceOnly` with the exchange-confirmed position size. | code: `venue.py` `place_protection` 932 (closePosition 941, fallback 959), `KIND_FUTURES_REDUCE` 51 |
| The stop uses `closePosition`, so Binance sizes it to the whole position at trigger. A resting reduce-only LIMIT for the whole position is therefore not "more than the position" while the position is whole. | stop sizing: documented (S1, S2). Behaviour of both together: must be proven on demo |
| Whether Binance accepts a reduce-only LIMIT for the full position while a `closePosition` stop exists on the same side, and what it does with the LIMIT at stop trigger (reject, cancel or ignore it), is not stated on the pages found. | must be proven on demo |
| Reduce-only orders can be rejected (code -2022 `REDUCE_ONLY_REJECT`) or auto-cancelled when a higher-priority reduce-only order would make the position smaller than the sum of reduce-only orders. | documented (S3, S4) |

Why LIMIT and not TAKE_PROFIT or TAKE_PROFIT_MARKET:

- TAKE_PROFIT_MARKET is a conditional order. It sits in the Algo list and fires a market order when the mark price reaches the trigger. It would fill as a taker with slippage and would be read back through the same Algo path as the stop. It needs no new venue method. It also cannot be a resting order in the sense the owner asked for (a price on the book).
- A LIMIT order rests on the book at exactly the target. It fills at the limit price or better. The owner asked for this.
- The cost: it is a regular order, not an Algo order. `list_open_bot_orders` already lists both conditional and regular orders (`venue.py` 1022), and `cancel_by_client_id(cid, conditional=...)` already takes the flag (`venue.py` 576). `place_exit` places a regular reduce-only order today (`venue.py` 1032), so the building block exists.

Client id: a new role letter is not needed. `lifecycle.tp_client_id` (137) already builds ids with role letter `t`. The resting order gets its own id with a distinct sequence so it never collides with polled take-profit part ids. The id is deterministic from the trade id, so `find_order` makes a retry safe (the same idempotence pattern as the exit order).

Rounding: the target is rounded to the tick toward the trade (long: round the sell price UP to the next tick, short: round the buy price DOWN) so the fill is never worse than 1R by a rounding step. The stop uses `round_stop` (`venue.py` 522) which aligns to the tick for its own side. The implementation card adds one `round_target` beside it.

## 2. Two orders on one position

The two orders are the stop (conditional, `closePosition`) and the resting LIMIT (regular, reduce-only). Binance has no link between them found in the documentation (see "Unverified statements" below). The bot must therefore be the only link.

Rule of the design: **the bot never relies on Binance to cancel the other order. After any close it cancels the leftover by id and then reads the open orders back.**

Sequence per case. "Read-back" means `list_open_bot_orders` plus `signed_position`.

(a) TP fills first.
1. A round (or the user data stream, item 5) sees that the TP order is `FILLED` or that the position is flat while the TP id is gone.
2. Cancel the stop by id (`cancel_protection`, same call `execute_exit` uses at `lifecycle.py` 1038). A Futures failure there is ignored today. For this path it must NOT be ignored: if the position is flat and the stop cancel fails, mark attention, because a closePosition stop on a flat position cannot open anything (Binance rejects `closePosition` triggers with no position, documented S1) but the order must still be removed.
3. Run `_finalize` and `_clear_leftover_orders` (`lifecycle.py` 932 and 1007). This cancels every bot-prefixed order on the symbol.
4. Read back: the open bot orders list must be empty and `signed_position` must be 0. If not empty, retry the cancel next pass and set attention `exit_failed`-style after the second miss (the pattern in `reconcile_trade`, CLOSING branch, `lifecycle.py` 1369).

(b) Stop fills first.
1. The stop fires. The position is flat. The reduce-only LIMIT is now an order with nothing to reduce. Binance behaviour for it is not stated on the pages found (cancel by the exchange, or it stays and is rejected at match). **must be proven on demo.**
2. The bot's existing path already handles a stop fill: `reconcile_trade` records `exchange_stop_triggered` and runs `_clear_leftover_orders`, which cancels the TP order by prefix (code: `lifecycle.py` 1007 to 1013).
3. Read back: open bot orders empty.

(c) Both in the same second.
1. The position can only be closed once. One order takes the position to 0. The other cannot increase it: the stop is `closePosition` and the LIMIT is `reduceOnly`, and Binance rejects a reduce-only order that would not reduce (documented S1, S3 -2022).
2. The bot decides the close reason from the fills it reads: if the exit fills on the TP order id carry the quantity, reason `take_profit_resting`; if the stop id carries it, `exchange_stop_triggered`. A mixed result (part from each) is possible in theory only when the TP partly filled (item 3). It then follows the partial rule.
3. Then step (a).3 and (a).4 run, so both orders are gone either way.
4. Must be proven on demo: that the exchange never fills both beyond the position (it cannot by the reduce-only rule, but the demo records it).

(d) Closed by hand (the customer closes on the Binance screen).
1. The position goes to 0. Both bot orders stay. The stop is `closePosition` and cannot act on a flat position. The LIMIT is reduce-only and cannot act on a flat position.
2. The next `reconcile_trade` sees no position and records the close (`finalize_exchange_close`, `lifecycle.py` 987) which calls `_clear_leftover_orders`.
3. Before that cleanup runs there is a window of up to one round (RECOVERY_INTERVAL_SECONDS 15 in `config.py` 342 and 695, or the 300 second poll when recovery is not running; the implementation card states which). In this window the customer could open a NEW position by hand on the same symbol. A reduce-only LIMIT then reduces the NEW position if it is on the same side as the closing direction. This is the one real hazard. Mitigation: the pre-entry check already cancels stale bot orders and refuses entry if a position exists (`lifecycle.py` 232 to 250). The design adds the same check to the recovery round: "position exists and no open trade row owns it, and a bot TP order exists: cancel the TP order and raise attention". The customer's own orders are never touched (`_bot_owned`, `venue.py` 373).

**Proof that no state leaves an order that could open or increase a position.**
- The stop is `closePosition` or `reduceOnly` (`venue.py` 941, 959). It cannot increase a position.
- The TP is `reduceOnly` by construction. A test (item 9) asserts that no order the bot places has `reduceOnly` False except the entry.
- Therefore the worst state is an order that CAN reduce someone else's new position. State (d) above is the only way. It is bounded by cancel-on-sight in the recovery round and by the pre-entry check.
- Hedge Mode is refused, so a reduce-only order never targets the opposite leg of a hedge.

## 3. Partial fills of the TP order

A resting LIMIT can fill in parts. This is the normal case on a thin book.

Detection: the order's `filled` quantity read from the exchange (`fetch_order` by client id, and the user data stream later). The poll compares it to the stored `filled_qty`.

Stop for the remainder: because the stop is `closePosition`, Binance sizes it to what is left. **No stop change is needed for a TP partial.** This is the main reason to keep `closePosition` for the stop. The fallback kind `KIND_FUTURES_REDUCE` stores an explicit quantity. For a trade whose stop is of that kind, the design replaces the stop through `move_stop` (`lifecycle.py` 1247: place new, verify, then cancel old) with the remaining quantity, and refuses to enable the resting order for an account whose stop falls back to reduce-only (a start-up check, item 8).

Take-profit rows: a single row, level 1, for the TP order. The implementation records the row as `partial` with the filled part (`filled_qty`, `avg_price`) at each poll and `filled` at the last part. `_expected_remaining` (`take_profit_run.py` 108) subtracts only rows in state `filled`. It would therefore ignore the partial row. The card must decide between two safe options:
- Option A (recommended): add a state `partial` to the sum used by `_expected_remaining`. This changes a money path function and needs its own mutation tests.
- Option B: do not store a row until the order finishes (`FILLED`, cancelled or expired). `remaining` is then read from the exchange position, which `execute_exit` already does (`lifecycle.py` 1016 onward, `min(abs(signed), trade.quantity)`).

Card M's display logic (the `partial_figures` helper) reads rows in state `filled`. With option B a partly filled TP shows no banked amount until it ends. With option A it shows at once.

Rest of the position after a partial: it stays under the stop. The TP order keeps resting for what is left. If the price moves back and the stop fires, the stop closes the rest and the TP order is cancelled (item 2b).

Cancel and replace of the TP order is never done on a partial. The quantity of a resting reduce-only order shrinks with the position by itself only if Binance does so; **must be proven on demo** (documented behaviour in S4 is that reduce-only orders may be cancelled or reduced when the position shrinks, so a surplus must not remain).

## 4. Interaction with stop moves

Every place that cancels or replaces orders (code, from `lifecycle.py`):

| Place | Line | What it cancels | Can it touch the TP order? |
|---|---|---|---|
| Pre-entry stale check | 232 to 250 (`cancel_by_client_id` at 245) | every bot-prefixed order, before a NEW entry | Only before an entry. There is no trade yet, so no TP order should exist. A TP found here is stale and is right to cancel. |
| `_clear_leftover_orders` | 1007 to 1013 | every bot-prefixed order, after a close | Yes, and that is wanted: it is the post-close cleanup. |
| `execute_exit` stop cancel | 1038 (`cancel_protection`) | the stop by its id | No, id-specific. |
| `move_stop` | 1313, 1328 (cancels the NEW stop on failure), 1334 (cancels the OLD stop) | stop ids only | No, id-specific. |
| `_cleanup_stale` | 1454 to 1466 | every bot-prefixed order whose id is not in `keep`, where `keep` is only the current stop id | **YES. This would cancel a resting TP order every cycle.** |
| `venue.cancel_by_client_id` caller in `venue.py` | 608 | by id | No. |

Finding: `_cleanup_stale` is the one place that would destroy the TP order by accident. The implementation card must add the trade's TP client id to `keep` (and only when the setting is on and the trade owns a TP row). A mutation test removes it and must fail (item 9).

`move_stop` places the new stop first, verifies it, then cancels the old one, so there is no unprotected window. It never cancels the TP order. It cannot duplicate it either, because the TP id is a separate sequence.

Profit lock (`PROFIT_LOCK_R`, `config.py` 479 to 483, `trader._live_profit_lock` 2244): moves the stop to entry plus the cost buffer once the best price has gone `profit_lock_r` x R past the entry. This uses `move_stop`, so it leaves the TP alone. Interaction to state plainly: with a TP at exactly 1R and a profit lock at 1R or less, the lock may move the stop to break even, and the TP still fills at 1R. A lock above 1R never triggers (the trade is closed first). No conflict.

Take-profit stop actions (`take_profit.py` `stop_action`: none, breakeven, trail): used only by the polled layer. With the resting order ON, the polled layer is OFF for that trade (item 8), so no stop action runs.

## 5. Fill detection and accounting

Model: the last-level close path from Card N (`take_profit_run._live_level` with `is_last`, closing through `lifecycle.execute_exit(reason="take_profit")`, then `_record_full_close`).

Detection options:
1. Poll (round every 15 seconds in recovery, 300 seconds in the main loop, see `config.py` 342 and 652). Latency up to one interval. After the fill the position is flat and the stop is still resting until the bot cancels it. In that window the stop cannot act (closePosition on flat). Exposure is zero in money terms, one order of clutter.
2. User data stream (`ORDER_TRADE_UPDATE`): lower latency. It needs a listen key keepalive and reconnect handling. **Not proposed for the first version.** Poll only, since the protection has no money window (previous bullet).
3. Read-back after every cancel and after every restart (item 6).

Accounting after a TP fill:
- status `closed`; `close_reason` = a new constant `take_profit_resting`; `exit_order_id` = the TP order id; `exit_price` = the average of the exit fills (`venue.realized_exit` 1046).
- pnl: `_finalize` computes from the exchange fills since opening, capped at the original quantity, gross (`lifecycle.py` 932, Card M audit). A resting fill goes through the same function, so parts are counted once.
- Fees: `fills_fee_quote` (`venue.py` 432) sums the commission on the fills and stores `entry_fee_quote` and `exit_fee_quote`. **The real fee is read from the account's own fills, never assumed.** Fee asset other than USDT (BNB) is handled by the existing conversion in `fee_value`.
- Funding: `funding_quote`, separate, as today.
- `live_slot`: freed because the status is terminal.
- Give-back alert: per-unit R, no quantity, no change.
- Telegram: one exit line "Exited ... (take profit)" through the existing exit message, with the new reason text.
- History and dashboard: they read the trade row. Card M's helper shows a remaining of 0 for a fully closed trade and is not called for terminal trades.

Maker or taker class of the fill (owner question):
- A LIMIT order that rests on the book before it trades is a maker order. The part that executes immediately on arrival is a taker (documented S6). Because the bot places the TP when the price is at the entry and the target is 1R away, the order will rest and fill as maker in the normal case.
- If the market gaps through the target before the order is placed (late placement after an outage), the order may be marketable on arrival. Then it fills as taker at a better price than the limit. The design allows this and does not skip the order. The real class shows in the fill (`maker` flag in the trade list, **must be proven on demo** that the field is present on the fill returned by ccxt) and in the commission amount.
- The fee rate depends on the account tier and on BNB discount. The bot does not assume a rate. It reads `commission` and `commissionAsset` from each fill.

## 6. Restart and outage behaviour

State kept in the database: the TP client id sequence and the row. After a restart the bot has no memory of the exchange, so it reads back.

Start-up reconciliation (per account, per symbol with a bot trade or a bot order):
1. Read the position and the open bot orders.
2. Trade open and position held: expect the stop and the TP order. If the TP is missing and the row says not filled, re-place it by the deterministic id (`find_order` first). If the stop is missing, the existing protection repair runs first. The TP is never placed before the stop is confirmed.
3. Trade open, position flat: finalize through `finalize_exchange_close`, cancel leftovers.
4. Trade closed or no trade, bot orders present: cancel them (`_clear_leftover_orders` pattern) and log once. This covers "orders left after a trade the bot thinks is closed".
5. A position with no trade row: existing behaviour (attention, entry refused). The TP is not placed.

Outage cases:
- Bot down, TP fills on the exchange: on restart step 3 books it. The stop was still resting while the bot was down. It cannot act on a flat position.
- Bot down, stop fires: step 3, TP cancelled in cleanup.
- Bot down, customer closes by hand: same as 2(d), bounded by cancel-on-sight.
- Binance down at placement time: the TP is placed after the stop is confirmed. A failed placement is not an error for the trade: the stop protects, the trade runs without the resting target, and the next pass retries (bounded, e.g. 3 tries, then attention `tp_order_unavailable`, no change to the trade).

## 7. Existing trades opened before the setting is switched

Proposed rule (not run, no migration is written here):
- The setting only decides trades opened AFTER it is on. A trade that has no resting-order row when the setting is switched on is left to its current mechanism (the polled layer, or stop only). This matches the Card N rule: an open trade follows its stored state, configuration decides only trades that have nothing stored yet.
- Switching the setting OFF while a resting order exists: the order is not cancelled by the switch. The trade keeps its stored TP row and the order stays until the trade closes. Cancelling it would be a silent change of an open trade's plan. The owner can cancel it by closing the trade.
- No database migration is needed if the row is stored in the existing take-profit rows table with a new `kind` value. If the implementation needs a new column, it ships as an additive migration the owner runs himself, after the open trade closes.

## 8. Interaction with take_profit.py layers

Today: `take_profit.py` holds presets (default `example_five_step`, Card N adds `full_close_1r`). `take_profit_run.py` polls and acts through market orders.

Combination table:

| Resting setting | Polled preset | Result |
|---|---|---|
| OFF (default) | any | Today's behaviour. Nothing new. |
| ON | `example_five_step` | REFUSED at start-up. A five-step ladder sends partial reduce-only market orders for part of the position. A resting order for the whole position would compete with those parts for the same units. |
| ON | `full_close_1r` | REFUSED at start-up. Both aim at a full close at 1R and would race. |
| ON | no preset (layer off) | ALLOWED. Only the resting order manages the target. |

The check runs once at start-up and again in the config validator, with a plain log line and a refusal to start the layer. It never changes a setting. Per-trade rule: a trade that owns a resting-order row is skipped by `manage_live` (the polled layer ignores it).

The profit lock (item 4) is compatible. Strategy exits (EMA cross, Donchian channel) still call `execute_exit` and cancel both orders through the close path. If a strategy exit and the TP fill meet, the stop cancel and cleanup are idempotent.

## 9. Test plan

### 9.1 Unit tests with mutations (fake exchange `tests/fake_binance.py`)

Each test must fail under its mutation; the mutation is temporary and never committed.

| Test | Mutation that must fail it |
|---|---|
| TP placed once, after the stop is confirmed, price at entry plus R (long) and minus R (short) | place before the stop is confirmed; flip the short sign |
| TP quantity equals the whole position, `reduceOnly` true, type LIMIT, GTC | drop `reduceOnly`; use `trade.quantity` when the exchange position is smaller |
| `_cleanup_stale` keeps the TP id | remove the id from `keep` |
| TP fill closes the trade, cancels the stop, leaves no bot order, pnl counted once | skip the stop cancel; double count the filled part |
| Stop fill cancels the TP order | skip `_clear_leftover_orders` |
| Same-round TP and stop: one close only, reason follows the fills | always use the stop reason |
| Partial TP fill: stop stays `closePosition`, remaining read from the exchange, rows consistent with `_expected_remaining` | count planned instead of filled |
| Hand close leaves orders, recovery cancels them, new position by hand not reduced | remove cancel-on-sight |
| Restart with TP missing re-places it by the same id, no duplicate | non-deterministic id |
| Setting OFF: nothing is placed, behaviour byte-identical to today | default switched on |
| Setting ON with a polled preset: start-up refuses | remove the check |
| No order the bot places has `reduceOnly` false except the entry | place the TP without `reduceOnly` |

### 9.2 Fake-exchange scenario list (items 2, 3, 6)

Needs a small addition to `FakeBinance`: a resting regular LIMIT order that fills when `move_price` crosses it, a partial fill by configured fraction, an option to refuse a reduce-only order that exceeds the position, and a switch that cancels or keeps the LIMIT when the position goes flat (so both Binance behaviours are covered until the demo decides).

Scenarios:
1. TP fills first.
2. Stop fills first.
3. Both in the same round.
4. Closed by hand, then a new hand position on the same symbol.
5. TP partial 30 percent, then price returns to the stop.
6. TP partial 30 percent, then the rest fills.
7. Restart with TP resting; restart with TP missing; restart with trade closed and a TP still on the book; restart with position flat and both orders on the book.
8. TP placement rejected (-2022 and a network error), three retries then attention.
9. Exchange cancels the TP by itself (priority rule S4): the bot re-places once, then attention.

### 9.3 DEMO script the owner runs himself

File to create in the implementation card: `ops/testnet/check_resting_take_profit.py`, in the style of `ops/testnet/check_multi_position.py`. The owner exports his own demo keys in his own shell. Claude never sees a key and never runs the script. The script prints its steps and never prints a key or a signature. It places real DEMO orders only, refuses to run against live endpoints, and cleans up after itself.

Steps and exact pass conditions:

| Step | Pass condition |
|---|---|
| P1 Open a small demo long, confirm stop | stop is on the Algo list with `closePosition` true |
| P2 Place the TP LIMIT reduce-only GTC at entry plus R for the whole position | order status `NEW`, `reduceOnly` true, price on the tick, accepted with the stop present (answers item 1) |
| P3 Move the demo price through the target (limit the demo market with a counter order if needed) | TP status `FILLED`, position 0 |
| P4 After P3, read the stop | stop is gone by Binance itself, or still present; record which (answers the unverified claim (a)) |
| P5 Bot cancels leftovers | open bot orders list empty, position 0 |
| P6 Repeat P1 and P2, then let the stop fire first | TP order is cancelled by Binance, or stays; record which (answers item 2b) |
| P7 Repeat P1 and P2, then close by hand | both orders remain until the bot cleans up; record that the LIMIT stays reduce-only |
| P8 Repeat P1 and P2, touch the target by one tick and reverse | record whether the LIMIT filled, partly filled or stayed (answers the unverified claim (b)); record the fee class from the fill |
| P9 Partial fill: place a TP for the whole position and a counter order of half the size at the target | filled part equals the counter size, stop remains `closePosition`, remaining equals half |
| P10 Reduce-only above position: place the TP with a quantity above the position | record the exchange reply (-2022 or accepted and trimmed) |
| P11 Read the fills | `commission`, `commissionAsset` and the maker flag present on each fill |

The script ends with one line per step: `PASS` or `FAIL` plus the recorded observation. Any `FAIL` blocks the implementation.

## 10. Remaining risks, ranked

1. **Hand-opened position after a hand close, before cleanup.** A reduce-only LIMIT left on the book can reduce a NEW position the customer opens on the same symbol. Bounded by cancel-on-sight in the recovery round, window up to 15 seconds. Highest because it touches the customer's own money.
2. **Unverified exchange behaviour when stop and LIMIT meet.** What Binance does with the resting LIMIT when the stop fires, and whether it accepts the pair at all, is not documented on the pages found. The demo decides. If it does not accept the pair, this design does not ship.
3. **`_cleanup_stale` cancelling the TP every cycle** if the keep set is not extended. Silent: the feature would appear to work and never fill. Covered by a mutation test.
4. **Touch versus trade-through.** A price that only touches 1R may not fill a resting LIMIT, and the price can reverse to the stop. In that case the trade ends at the stop although the chart showed 1R. A polled market close (today) acts when the price is seen at the target. The owner trades off a guaranteed price against a guaranteed fill. See "Unverified statements" (b).
5. **Stop-cancel-before-close window** in `execute_exit` (Card N finding): the stop is cancelled before the close order. For the resting order the close is the exchange's own fill, so the window is not created by this feature. It remains for every strategy exit and is not changed here.
6. **Partial fill bookkeeping.** `_expected_remaining` counts only `filled` rows. Option A touches a money-path function.
7. **Order loss by exchange priority rules** (S4): a reduce-only order may be cancelled by Binance. The bot must re-place once and then raise attention.
8. **Fee class surprise** when the order is marketable on arrival (late placement). The real fee is read, so no error, but the cost differs from a maker fill.
9. **Placement failure.** The stop protects; the trade simply has no target. Low impact.
10. **Polling latency** after a fill: up to one poll interval of clutter, no money exposure.

---

## Unverified statements (owner correction)

**(a) "USDT-M futures has no way to link a TP order and a stop order so one cancels the other."**
- Checked: the New Order page (S1), the New Algo Order page (S2), the order types in S5, and the old developer thread https://dev.binance.vision/t/binance-futures-oco-order-or-sl-tp/5460. The pages list `closePosition` and `reduceOnly` but no OCO type or linking parameter for USDT-M futures.
- Status: **not verified, must be proven on demo.** Absence from a page is not proof of absence in the product. The Binance app itself offers a "TP/SL" feature for a position. Whether that is a linked pair at the API level, and whether it can be placed through the API, is not stated on the pages found.
- Design consequence: this document assumes NO link. The bot cancels the leftover itself (item 2). If a link exists, it can only reduce risk and the bot's cancel stays as the second line.

**(b) When a resting reduce-only LIMIT fills: touch only, or trade-through only.**
- The order types FAQ (S5) says a buy limit fills at or below its price and a sell limit at or above, with price priority. It does not say whether the price merely touching the level fills the order, nor how queue position works at that level.
- Status: **not verified, must be proven on demo** (step P8).
- General exchange behaviour (not Binance documentation): orders at a price level fill in time order. An order at the exact touched price fills only after the orders ahead of it at that price. If the market touches 1R, trades once and moves away, an order late in the queue may get no fill or a partial one. An order priced one tick inside the touched level fills first. Treat this as a hypothesis the demo must test, not a fact.
- Practical effect on a 1R target: a trade can reach the exact 1R price on the chart and not fill. If it then reverses to the stop, the result is a full loss where a polled market close at the target would have banked 1R. A trade can also fill only in part at 1R and keep the rest under the stop. Expect fewer full 1R fills than the chart suggests. The size of this effect is unknown until measured on demo, and no figure for it is given here. A mitigation to evaluate later: place the LIMIT one tick inside the target. It costs one tick per winning trade and raises the fill chance. Not part of this design.
- Unfilled part after touch and reverse: the order simply keeps resting at its price (GTC). It fills later if the price returns. The stop still protects the position. The leftover is cancelled by the close path (item 2).

**Fee class for the fill.** Maker when the order rests before it trades, taker for any part that executes on arrival (documented S6). The bot does not assume a rate. It reads `commission`, `commissionAsset` and the maker flag from each fill through `fills_fee_quote` (`venue.py` 432) and stores `exit_fee_quote`. The demo step P11 proves the fields exist on the fill the bot receives.

---

## Out of scope

Source code, tests, settings, a database migration, the user data stream, a tick-inside placement option, any change to the polled layer, and any deploy or restart. The owner decides when and whether a later card implements this.
