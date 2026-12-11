# Take-profit order at 1R held by Binance: design (revision 2)

Status: DESIGN ONLY. No code, no setting, no test and no deploy comes with this document. The owner approves it in writing first. Only then does the reviewer write the implementation card.

Revision 2 (2 Dec 2026) replaces the resting LIMIT order of revision 1 with a conditional TAKE_PROFIT_MARKET order with `closePosition=true`, the same family as the existing protective stop. The owner's reason: profit should be realised without relying on a fill that may not happen. A LIMIT at 1R fills only when the market trades through that price. A trigger sends a market order when reached, so a touch is enough.

Goal: when a trade opens and its protective stop is confirmed, the bot also places a conditional take-profit with `closePosition=true` at entry plus 1R (long) or entry minus 1R (short). R is `take_profit.risk_distance(entry, initial_stop)`, that is `|entry - initial_stop|` (`take_profit.py` 169). When Binance triggers it, the trade is closed, the stop is cancelled, and the strategy waits for its next signal. Same code path for every account, no owner-specific flag, default OFF, and the owner edits the setting himself.

## How to read the evidence tags

- **code**: read in this repository at the cited file and line (origin/main at the time of writing). Line numbers drift. The implementation card re-reads each one.
- **documented**: stated on a Binance page, with the link and, where it is a quote, the exact words.
- **must be proven on demo**: not stated on a page found, or ambiguous. The demo script in section 13 decides it before any live use.
- **not verified**: memory, a search-engine summary, or a page that could not be opened.
- **reported by users**: seen in developer-forum threads. Never treated as documentation.

### Honest limit of the Binance evidence in this revision

When this revision was written, `developers.binance.com` could NOT be opened from the working container (DNS failure: the host is outside the allowed network domains). Search-engine result summaries were available. Therefore:

- Every sentence in quotation marks that is attributed to a Binance page below was supplied in the owner's card (O2) and was not re-read by Claude on the page. They carry the tag "documented (quoted from the card, page not re-read)".
- Statements taken from search summaries carry the tag "not verified (search summary)".
- The reviewer or owner should open the three pages in a browser once and confirm the quotes before the design is approved. This is listed as a pre-approval check in the section "Before approval".

## Binance sources

- S1 New Algo Order: https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order
- S2 Error codes: https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code
- S3 New Order (regular endpoint): https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api
- S4 Failed futures orders FAQ: https://www.binance.com/en/support/faq/detail/360039707291
- S5 Fee FAQ: https://www.binance.com/support/faq/360033544231

Quotes available (from the card, page not re-read):

- S1 on `closePosition`: "Close-All, used with STOP_MARKET or TAKE_PROFIT_MARKET".
- S2 -2021: "Order would immediately trigger".
- S2 -4142: "REJECT: take profit or stop order will be triggered immediately".
- S2 -4045: "Reach max stop order limit".
- S1 on `priceProtect` (card wording, not a quote): for STOP_MARKET or TAKE_PROFIT_MARKET it compares MARK_PRICE and CONTRACT_PRICE against the symbol's `triggerProtect` from exchangeInfo.

Search summary of S1 (not verified): endpoint `POST /fapi/v1/algoOrder`, `algoType=CONDITIONAL`, types STOP_MARKET, TAKE_PROFIT_MARKET, STOP, TAKE_PROFIT, TRAILING_STOP_MARKET, `closePosition` cannot be sent with `reduceOnly`, `workingType` is MARK_PRICE or CONTRACT_PRICE with CONTRACT_PRICE as default, `priceProtect` is "true" or "false" with default "false". The migration of conditional orders to the Algo service is dated 2025-12-02 by one third-party source and 2025-12-09 by another. Neither date was read in a Binance page.

---

## 1. Order type and parameters

**Chosen type: conditional `TAKE_PROFIT_MARKET`, `algoType=CONDITIONAL`, `closePosition=true`, no quantity, no `reduceOnly`, no `timeInForce`.**

New Algo Order parameters for this order (S1; names from the search summary, not verified on the page):

| Parameter | Value | Note |
|---|---|---|
| algoType | CONDITIONAL | fixed |
| symbol | the account's symbol | |
| side | SELL for a long, BUY for a short | the closing side |
| type | TAKE_PROFIT_MARKET | |
| triggerPrice | target rounded as in section 1.2 | |
| closePosition | true | quote on S1: "Close-All, used with STOP_MARKET or TAKE_PROFIT_MARKET" (documented, quoted from the card) |
| workingType | see section 2 | |
| priceProtect | see section 2 | |
| clientAlgoId | the bot's deterministic id (1.3) | |
| quantity | NOT sent | closePosition is sized by Binance at trigger time |
| reduceOnly | NOT sent | closePosition and reduceOnly cannot be combined (not verified on the page, search summary; the existing code already avoids the combination, `venue.py` 941 and 959) |

Because no quantity is sent, the step-size rounding problem (for example a 0.04 position in 0.01 steps) does not arise. The same is already true of the stop (`closePosition`, `venue.py` 941).

### 1.1 How the stop is placed today, and how the target reuses that path

`venue.py` `place_protection` (932):

- builds `base_params = {"stopLossPrice": trigger, "workingType": "MARK_PRICE", "clientOrderId": client_id}` where `trigger = self.round_stop(stop_price, side=side)` (933 to 934);
- first attempt: `client.create_order(symbol, "market", stop_side, None, None, {**base_params, "closePosition": True})` (about 941), stored as kind `KIND_FUTURES_CLOSE`;
- fallback only when the failure allows it (`may_fall_back_to_reduce_only`): the same call with `reduceOnly` and the exchange-confirmed position size (about 959), stored as `KIND_FUTURES_REDUCE`;
- ccxt 4.5.88 turns `stopLossPrice` into the Algo endpoint call; the order is then listed as a conditional order (`trigger: True`).

The take-profit reuses this path with one new venue method, `place_take_profit`, that:

- builds `{"takeProfitPrice": trigger, "workingType": <section 2>, "clientOrderId": client_id}` (ccxt's parameter name for a take-profit trigger; **must be proven on demo** that ccxt 4.5.88 maps it to `TAKE_PROFIT_MARKET` on the algo endpoint with `closePosition`);
- calls `create_order(symbol, "market", tp_side, None, None, {**base_params, "closePosition": True})`;
- has NO reduce-only fallback. If `closePosition` is refused, the take-profit is not placed (section 7). A fallback with a quantity would bring the step problem back and a reduce-only conditional order that survives the position is still a hazard.

Read-back and cancel use existing methods:

- `list_open_bot_orders` (`venue.py` 1022) already lists conditional orders (`{"trigger": True}`) and regular orders, filtered by the bot prefix (`_bot_owned`, 373);
- `cancel_by_client_id(cid, conditional=True)` (576) cancels by id and treats "order not found" as success;
- a `get_take_profit` read, like `get_protection` (1004), returns state, trigger, side, closePosition and workingType for the "match" test in section 6.

### 1.2 Trigger rounding

The target must never trigger EARLIER than 1R and, by the owner's rule, never BELOW 1R in value:

- long: the target is above the entry and the order is a sell. Round the trigger UP to the next tick (`ceil_to_step(target, tick)`), so the trigger is never below 1R.
- short: the target is below the entry and the order is a buy. Round the trigger DOWN (`floor_to_step`), the mirror.

The stop does the opposite for risk reasons (`round_stop`, `venue.py` 522: a long's stop rounds up, a short's rounds down, so realised risk is never larger). A new `round_target` sits beside it. One tick of rounding can only make the target slightly harder to reach, never easier. The tick comes from `_require_ready()` rules as for the stop.

### 1.3 Client id scheme

`lifecycle.tp_client_id` (137) builds ids with role letter `t` for the polled layer's market parts. The resting target needs a distinct, deterministic id so a retry finds it with `find_order` first and never duplicates it. Proposal: a new role word in `client_id(trade, "target", attempt)`, same hash base as the stop id, with a different role letter, so `_bot_owned` still matches by prefix and no existing id can collide. The final character set and length must satisfy Binance's client id rules (not verified on the page; the existing ids already pass).

### 1.4 Old argument removed

Revision 1 argued that TAKE_PROFIT_MARKET was unsuitable. That argument is deleted. The owner's decision stands: a trigger realises profit on a touch.

## 2. workingType and priceProtect

**workingType**

- MARK_PRICE: the exchange's fair-value index. It moves smoothly and ignores a single odd trade. The stop uses it today (`venue.py` 934). A wick on the last price that the mark price does not follow will NOT trigger an order working on MARK_PRICE.
- CONTRACT_PRICE (last traded price): follows every trade, so it triggers on any wick that reaches the level. The research behind this feature measured the target against candle highs and lows, which are last-price values. A target on CONTRACT_PRICE matches that measurement. The cost is that one thin, odd trade can trigger the order, and the fill is still a market order at whatever the book then offers.

Recommendation (owner decides): **target on CONTRACT_PRICE, stop unchanged on MARK_PRICE.** Reason: the target exists to catch the touch the research counted, and the mark price may never show a wick the last price made. The stop keeps MARK_PRICE because it is the protective order and a spurious trigger on a thin trade costs a real loss. Using two reference prices means the two orders can disagree for a moment; that cannot create an unprotected state because each order is independent and `closePosition` cannot open a position.

Tags: the existence of both values: documented (search summary of S1, not verified on the page). Which one triggers a TAKE_PROFIT_MARKET at a touch, and the exact behaviour at equality (price exactly on the trigger): **must be proven on demo** (section 13, step D7).

**priceProtect**

- What it does (card wording of S1): for STOP_MARKET or TAKE_PROFIT_MARKET, the order is only triggered when MARK_PRICE and CONTRACT_PRICE are within the symbol's `triggerProtect` (from exchangeInfo) of each other.
- Effect: in a fast move where last price and mark price diverge by more than the protection band, an order with `priceProtect=true` waits instead of firing.
- Recommendation: **`priceProtect=false` for the target** (the Binance default per the search summary, not verified). A protected target could fail to fire in the very spike that touched 1R. Leave the stop as it is today (the existing call does not set it). Whether the existing stop call needs it is out of scope.
- Tag: must be proven on demo (step D8 records whether `priceProtect` is accepted and returned on read-back).

**Not used:** the `GTE_GTC` time in force that users mention in developer-forum threads (reported by users). It is not in the official documentation, so it is never sent.

## 3. Two closePosition orders on one position

The stop and the take-profit both carry `closePosition=true` on the same symbol and position.

- Whether Binance accepts a second `closePosition` conditional order on the same side or position: **must be proven on demo.** The algo page does not say (search summary found no statement).
- What happens to the other order when one fills: **must be proven on demo.** The page does not state that the other is cancelled, or that it is kept. Users report leftovers (reported by users). The design assumes it is kept.
- Correction of revision 1: revision 1 said Binance "rejects closePosition triggers with no position, documented S1". The page does not state this. That sentence is **withdrawn** and the statement is downgraded to **must be proven on demo.** Nothing in this design depends on it.

What the demo must record (section 13, steps D2 to D6):
1. Whether the second `closePosition` order is accepted, rejected (code and message), or replaces the first.
2. After the stop fires: state of the target (open, cancelled, expired, rejected), and the reverse.
3. After a hand close: state of both.
4. After a hand close and a NEW hand-opened position on the same symbol: whether the surviving order triggers against the new position when its trigger is reached (this is the hazard of section 5).
5. Whether the order list shows both orders and their `closePosition` flag.

If the exchange refuses two `closePosition` orders, this design does not ship: a reduce-only quantity order would be the only alternative and that is a separate design.

## 4. Orders that would trigger at once

Errors (S2, quoted from the card, page not re-read): -2021 "Order would immediately trigger" and -4142 "REJECT: take profit or stop order will be triggered immediately". Meaning (read from the names, not verified on demo): the trigger is already at or beyond the market for the workingType's reference price.

**Rule.** If the take-profit cannot be placed because the price is already at or beyond the target, the bot closes the position at market through the existing exit path, `lifecycle.execute_exit(reason="take_profit_immediate")`, a distinct close reason. The trade is booked once, by the normal close path.

Two ways the rule is reached, both lead to the same action:
1. Pre-check before the call: read the reference price for the chosen workingType. Long: if price >= trigger. Short: if price <= trigger.
2. Reaction to the exchange: -2021 or -4142 on the placement call.

Cases:

| Case | Long | Short |
|---|---|---|
| Target not yet reached, normal | place the order | place the order |
| Price beyond the target after an outage or a late placement | price >= trigger: close at market, reason `take_profit_immediate` | price <= trigger: same |
| Price exactly on the trigger | treated as reached (>= / <=). What Binance does at equality is **must be proven on demo** (D7); the pre-check makes the bot independent of it | same |
| Price moves through the target between the pre-check and the call | the call returns -2021 or -4142: same close | same |
| Close at market also fails | `execute_exit` returns "deferred": the trade stays `closing`, the stop is re-placed by `reconcile_trade` (see section 11) | same |

Booked once: the trade status change is a compare-and-swap in `execute_exit` (`lifecycle.py` 1026), the exit order has a deterministic client id with `find_order` first, and a second caller gets "busy". If a take-profit order had somehow been placed before the close, `_clear_leftover_orders` (1007) cancels it.

**Conditional order limit, error -4045 "Reach max stop order limit".** The bot holds at most these conditional orders per symbol: 1 stop, 1 take-profit, and a THIRD for a moment during a stop move, because `move_stop` (`lifecycle.py` 1247) places the new stop first, verifies it, and only then cancels the old one. So the peak is 3 per symbol and 2 at rest. **The numeric limit is not verified**: no Binance page found states it. Consequences at the limit:
- take-profit placement hits -4045: placement failure rule (section 7), the stop stays.
- stop replacement hits -4045 because the take-profit holds a slot: `move_stop` already cancels the NEW id on failure and keeps the old stop (`lifecycle.py` 1313 and 1328). The stop stays at its old price. The profit lock or a breakeven move would silently not happen. The demo records the limit (D11). The implementation card must log this case with its own reason.

## 5. Leftover orders are the main hazard

A `closePosition` conditional order left on the book after its trade ended closes WHATEVER position then exists on that symbol when its trigger is reached, including a position the customer opened by hand. That is worse than a reduce-only limit. Binance does not document an automatic cancel of the other order when the position closes (not verified). Users report leftovers (reported by users).

Design:

1. **Cancel by id after every close of any kind**: take-profit, stop, strategy exit, emergency exit, hand close. The existing close path does this once per close: `_clear_leftover_orders` (`lifecycle.py` 1007 to 1013) cancels EVERY bot-prefixed order on the symbol, and it is called from `_finalize` and `finalize_exchange_close` (987). The step is best effort today (a failure is logged and never stops the close). For this feature a failed cleanup must set attention and be retried (below), not only be logged.
2. **Cancel on sight**: every round, for every account that has the setting on, list the open bot orders. Any bot-prefixed conditional order that no OPEN trade of that account owns is cancelled and logged with `leftover_cancelled`. The customer's own orders are never touched (`_bot_owned`, `venue.py` 373).
3. **Cancel before every new entry**: the existing pre-entry check (`lifecycle.py` about 232 to 250) cancels stale bot orders and refuses entry when a position exists. Kept as is.
4. **Read back to confirm**: after each cancel, list the open bot orders again. A cancel counts as done only when the list no longer shows the id.

**Longest time a leftover can exist.** Correction of revision 1, which said about 15 seconds. What the code does:
- `scheduler.run_recovery_forever` (301 to 312) sleeps `RECOVERY_INTERVAL_SECONDS` (default 15, `config.py` 342 and 695) between rounds.
- But `recover_once` (235 to 252) visits only accounts with live trades that are NOT "open with a verified stop": a healthy open trade is skipped, and an account with no open trade is not visited at all.
- A healthy open trade is visited by the poll loop, `POLL_INTERVAL_SECONDS` default 300 (`config.py` 652).
- Therefore, after an exchange-side event the bot did not itself cause (the stop fired, the target fired, the customer closed by hand) the bot can learn of it only at the next POLL round, up to about 300 seconds plus the round's own duration. During that time the surviving `closePosition` order can act on a new position.
- Closes the bot performs itself are cleaned in the same call, so a leftover exists for seconds there.

To reach the stated 15 seconds the implementation card would have to add the invariant check (section 6) to the recovery loop and make `recover_once` also visit healthy open trades and accounts that may hold leftovers when the setting is on. That is more exchange calls per round and must be costed: one open-orders call per account per symbol every 15 seconds.

**What would shorten it further:** the user data stream (`ORDER_TRADE_UPDATE` and the algo order update event, which exists as a separate event per a search result, not verified). It would tell the bot at once when an order fills or the position changes. It needs a listen key, keepalive and reconnect handling and is a large addition. **Recommendation for the first version: do not build it.** Use the 15 second recovery check. State the residual window (up to 15 seconds plus the round) to the owner.

**What this does not remove:** a hand close followed within the window by a hand-opened position on the same symbol and a trigger reached inside the same window. The probability is low and the consequence is a closed position the customer did not ask to close. It is the top risk in section 15.

## 6. Every-round invariant check (new)

Each round, for each open live trade of an account with the setting on, read the open bot orders and the exchange position. Then:

1. **Stop**: must exist and match.
2. **Take-profit**: if the setting is on and the trade has a target row, it must exist and match. If the trade has no target row, no take-profit order may exist.
3. **Leftover scan**: any other bot-prefixed order is cancelled (section 5).

"Match" means ALL of:
- client id equals the deterministic id for the trade and attempt;
- type equals STOP_MARKET (stop) or TAKE_PROFIT_MARKET (target);
- `closePosition` is true (or, for a stop of kind `KIND_FUTURES_REDUCE`, reduce-only with the exchange position size);
- side is the closing side of the trade;
- trigger price within one tick of the stored trigger;
- `workingType` equals the stored value;
- state is open, not triggered, cancelled or expired.

Repair rules:
- A missing or wrong order is repaired by its deterministic id: `find_order` first, then place. Each repair is logged with the reason (`missing`, `wrong_trigger`, `wrong_type`, `wrong_side`).
- **The stop has priority.** A take-profit is never placed or repaired while the stop is missing or unconfirmed. The stop repair path already exists (`reconcile_trade`, `lifecycle.py` 1352).
- A wrong take-profit is cancelled by id, read back, and re-placed. Never two at once.
- Limit: 3 repair attempts for the take-profit over 3 consecutive rounds (the number is a proposal, the owner may change it). After that the trade gets attention reason `take_profit_unavailable`, the repair stops, and the owner is alerted (Telegram, existing path). The trade keeps its stop.
- A failed check read (network or Binance error) is not a finding: it is logged and the next round retries. Two consecutive unreadable rounds set attention `orders_unreadable`.

**Guaranteed by this check:** a missing stop or target is noticed within one check round; a wrong trigger or type is noticed; the order of operations (stop first); a leftover is cancelled and verified by read-back at the next round.
**Not guaranteed:** the check runs only when the bot runs; between rounds the exchange can change; the read can be wrong or late; it cannot make Binance honour the documented behaviour.

## 7. Placement failure rule

If the take-profit cannot be placed after N tries, the trade keeps its stop, attention is set with the reason `take_profit_unavailable`, and the owner is alerted.

Proposal: N = 3, one try per round (15 seconds apart when the recovery loop runs the check, 300 seconds otherwise).

Two options for what then happens to the trade. The owner decides:

| Option | What happens | Cost |
|---|---|---|
| A. Keep the trade | Runs on its stop only, with no target. The strategy's own exit still applies. | The trade can give back the 1R it would have banked. The owner is alerted and may act by hand. No forced loss or fee. |
| B. Close the trade | Close at market through `execute_exit(reason="take_profit_unavailable")`. | Certain taker fee and slippage on a trade that may have run well. It also hits `execute_exit`'s stop-cancel-before-close sequence (section 11). Removes the "no target" state. |

Not chosen here. No default is proposed beyond A being the lower-action choice.

## 8. Interactions that change with the new type

- **`_cleanup_stale` (`lifecycle.py` 1454 to 1466)** keeps only the current stop id (`keep = {client_id(trade, "stop", ...)}`) and cancels every other bot-prefixed order. It would cancel the take-profit every cycle. The implementation card adds the target id to `keep` when the setting is on and the trade has a target row. A mutation that removes it must fail a test.
- **`move_stop` (1247)** places the new stop, verifies it, then cancels the old stop by id (1313, 1328, 1334). It never cancels or duplicates the target, because the target id is a separate id. It briefly adds a third conditional order (section 4).
- **Profit lock `PROFIT_LOCK_R` (`config.py` 479 to 483, `trader._live_profit_lock` 2244)** moves the stop through `move_stop`. Compatible, as before. A lock above 1R never triggers because the trade closes at 1R first.
- **Take-profit stop actions (breakeven, trail)** belong to the polled layer only. With a target row the polled layer is off for that trade, so they do not run.
- **Polled layer off for a trade with a target row**: `manage_live` skips it. Refusal table in section 12.
- **`_expected_remaining` (`take_profit_run.py` 108) and Card M's `partial_figures`.** The whole position closes through ONE conditional fill and the trade closes through the normal close path. No take-profit part row is written, so `_expected_remaining` equals the stored quantity until the trade is terminal, and `partial_figures` returns None (no filled row), so Card M's display shows today's figures. At close the trade is terminal and the partial display is not used.
- **The old partial-fill section is removed.** What can still happen: the market order Binance sends at trigger fills in several parts on a thin book. The bot books it as it books any market exit: `_finalize` takes the exchange's exit fills since opening, capped at the original quantity (`lifecycle.py` 932), sums them into `exit_price` (average) and `pnl`, and a part that is still open after the first read keeps the trade `closing` until the next pass (the existing "deferred" behaviour in `execute_exit`). Because the order is `closePosition`, Binance sizes it to what is left, so the stop and target never need a new quantity.

## 9. Accounting after a take-profit-market fill

The fill is a **taker** fill (a market order). No maker rebate.

Using the existing close path, as for any exchange-side close (`finalize_exchange_close`, `lifecycle.py` 987, then `_finalize` 932):
- **exit price**: average of the account's exit fills (`venue.realized_exit`, 1046).
- **exit fee**: read from the account's own fills (`venue.fills_fee_quote`, 432), stored in `exit_fee_quote`, in the commission asset converted by the existing `fee_value` (BNB handling). Never assumed. The fee rate is not stated in the design.
- **funding**: `funding_quote`, separate, as today.
- **pnl**: gross, from the exchange fills, parts counted once (Card M audit). Fees are separate columns.
- **close_reason**: `take_profit_market` when the target order's final read shows it triggered or filled; otherwise the existing `exchange_stop_triggered` or `closed_on_exchange` logic. How the close path tells them apart: it reads the final state of the target by id (like `cancel_protection` returns the final state of the stop, 1038), so the implementation card adds a `get_take_profit` read before the cleanup.
- **exit_order_id**: the algo order's resulting market order id when the read returns it; the target's client id otherwise. Must be proven on demo which field is returned (D9).
- **live_slot**: freed, the status is terminal.
- **Telegram**: one exit line "Exited ... (take profit)" through the existing exit message with the new reason text.
- **give-back alert**: per unit R, no change.

## 10. Re-entry after a take-profit close

From the Card N audit (item d, tests in `tests/test_full_close_preset.py`; Card N's PR is not open yet, so this is "from the Card N branch, pending its PR"):

- After a take-profit close (a reason other than `stop_loss`) no cooldown applies. `strategy_guards.evaluate` counts only `close_reason == "stop_loss"` (`strategy_guards.py` 209, constant `STOP_REASON`). The guards are also "off" by default, so the cooldown reads are inactive unless the owner's server sets them to "enforce". **The owner's server environment values were NOT read.**
- EMA: the crossover signal persists while its candle is the latest. The bot opens a new trade at once on the same signal in the next round (shown by test).
- Donchian and RSI: the signal is the last CLOSED candle, valid for the whole next candle and inside the entry window of `NEW_STRATEGY_ENTRY_WINDOW_MINUTES` (10). After a take-profit close inside that window, the bot opens again on the same candle (shown by test). The Donchian stop cooldown (`donchian_stop_cooldown_hours`, default 4.0, `config.py` about 519 and 530) counts only `stop_loss`. The EMA cooldown (`ema_stop_cooldown_hours`, default 0.0 = off, about 463 and 474) likewise.

Rule the bot needs: after a take-profit close it waits for a FRESH strategy signal and does not buy again on the signal that opened the closed trade. Proposal:
- Store the signal identity on the trade when it opens (strategy id, side, and the signal candle's open time). Column or an existing JSON field; if a column is needed it ships as an additive migration the owner runs himself.
- After a close with reason `take_profit_market` or `take_profit_immediate`, the entry gate refuses a signal whose identity equals the stored one. A signal with a different candle time passes.
- Where it lives: next to the cooldown in `strategy_guards.evaluate` (`strategy_guards.py` 177), as a new hit type that is ON whenever the resting-target setting is on, and not subject to the guards' off/observe/enforce mode (otherwise it would be silently off by default). The entry calls in `trader.py` consult `evaluate` already. The exact hook is for the implementation card.
- Test: for EMA, Donchian and RSI, a take-profit close followed by the same still-valid signal gives no new trade, and a fresh signal gives one. A mutation that drops the identity check must fail.

## 11. The stop-cancelled-before-close finding

File and lines read: `src/mba_bot/lifecycle.py`, function `execute_exit`.

```
1033  # -- 1. take the protective stop out of play, and learn if it already ran
1036      stop_cid = client_id(trade, "stop", trade.protection_attempt or 1)
1038      final = await venue.cancel_protection(kind=..., client_id=stop_cid)
1045      final = None  # Futures: reduceOnly makes the exit safe regardless
1047  # -- 2. exchange truth
1055      remaining = min(abs(signed), trade.quantity)
1072  # -- 3. the exit order, deterministic and idempotent
```

The sequence: the stop is cancelled (1038) and a Futures cancel failure is ignored (1045), then the position is read (1047 to 1055), then the exit order is sent (1072 onward). If the exit order then fails or is only partly filled, the function returns "deferred", the trade stays `closing` and the position has no stop until `reconcile_trade` re-places it (about two passes, Card N finding).

Is the new take-profit path affected? Two cases:
- **A take-profit trigger by Binance**: not affected. Binance, not `execute_exit`, sends the market order. The stop is cancelled afterwards by the close path.
- **A strategy exit or the `take_profit_immediate` close** goes through `execute_exit` and has the same window as every other exit. Line 1038 cancels only the stop id, so the take-profit order stays on the book during the window. That helps (a `closePosition` target is still live) and hurts (it is still live after the exit order fills, until `_clear_leftover_orders` runs, seconds).

No change to `execute_exit` is proposed here. **Item for a separate card:** reorder or guard step 1 so the stop is cancelled only after the exit order is confirmed, or re-place the stop at once when the exit is deferred.

## 12. Existing trades and the setting

Stored-state rule (kept): a trade follows the plan stored when it opened. The setting decides only trades that have nothing stored.
- A trade open when the setting is switched ON has no target row: it is left to the polled layer or to its stop only. The bot does not add a target to it.
- The setting switched OFF while a target order exists: the order is not cancelled by the switch, it stays until the trade closes (cancelled by the close path). Cancelling it would silently change an open trade's plan. The every-round check keeps validating a trade that owns a target row whatever the setting says now.
- No migration for the order itself. A new column (signal identity, section 10) would be an additive migration run by the owner after the open trade closes.

Combination table (checked at start-up and by the config validator, logged, never changes a setting):

| Resting-target setting | Polled preset | Result |
|---|---|---|
| OFF (default) | any | Today's behaviour. |
| ON | `example_five_step` | REFUSED. The ladder sends partial reduce-only market orders; a `closePosition` order would close what the ladder is managing. |
| ON | `full_close_1r` (Card N) | REFUSED. Both aim at a full close at 1R and would race. |
| ON | polled layer off | ALLOWED. Only the target manages the exit. |

## 13. Demo script (not written now)

File to create in the implementation card: `ops/testnet/check_resting_take_profit.py`, in the style of `ops/testnet/check_multi_position.py`. The owner types his own demo keys in his own shell. Claude never sees a key and never runs anything with a key. The script refuses to run against live endpoints, prints no key or signature, uses the smallest demo size, and cancels its own orders at the end. One line per step: PASS or FAIL plus the recorded observation. Any FAIL blocks the implementation.

| Step | Action | PASS condition and what is recorded |
|---|---|---|
| D1 | Open a small demo long, place the stop (`closePosition`, MARK_PRICE) | stop listed as conditional, `closePosition` true |
| D2 | Place the TAKE_PROFIT_MARKET target (`closePosition`) | accepted, listed with its id; records whether the second `closePosition` order was accepted, the reply and any error code |
| D3 | Fire the stop (move the demo price through it) | position 0; records the state of the target afterwards (open, cancelled, expired) |
| D4 | Repeat D1, D2, fire the target | position 0; records the state of the stop afterwards |
| D5 | Repeat D1, D2, close by hand | records whether each order remains |
| D6 | After D5 with a leftover, open a NEW small hand position, move the price to the leftover's trigger | records whether the leftover closes the new position (the hazard of section 5). The bot's cancel-on-sight must remove it first in the full test |
| D7 | Place the target with the trigger on the wrong side of the price, once for each workingType | records -2021 or -4142 or acceptance, with the exact message; records whether price exactly on the trigger triggers |
| D8 | Trigger by a touch of the trigger price, once with MARK_PRICE and once with CONTRACT_PRICE; once with `priceProtect=true` | records which reference price triggered, the delay, and whether `priceProtect` blocked it |
| D9 | Read the resulting market order | records fill price, commission, commission asset, the maker/taker flag (expected taker), the order id field that links the algo order to its fill |
| D10 | Stop and restart the script with both orders open | both still listed, ids unchanged (orders persist) |
| D11 | Place conditional orders on one symbol until a limit error | records the count at the first -4045 and its exact message |
| D12 | `closePosition` with reduce-only fallback not used: place the target with a quantity and `reduceOnly` and `closePosition` together | records the refusal code (confirms they cannot be combined) |

## 14. What is guaranteed and what is not

**Guaranteed (each tied to a check or a test):**
- The order sequence: the stop is confirmed before the target is placed (test: placing the target with an unconfirmed stop fails; mutation: skip the check).
- No order the bot places can open or increase a position: the stop and the target are `closePosition` (or the stop's reduce-only fallback), the entry is the only other order (test: assert on every placed order; mutation: drop `closePosition`).
- Leftovers are cancelled and verified by read-back: at once on every close the bot performs, and within the stated window (section 5) on an exchange-side or hand close (tests 2 and 3 of the fake-exchange list; mutation: remove cancel-on-sight).
- A missing or wrong stop or target is detected within one check round and repaired by deterministic id, or attention is set and the owner is alerted (invariant check tests).
- The trade is booked once (compare-and-swap in `execute_exit`, deterministic exit id, a test with the stop and target firing in the same round).
- A target that would trigger at once never sits on the book: the bot closes through the exit path instead.

**Not guaranteed by any design:**
- The fill price of a market order: slippage and gaps can fill the target worse than 1R, and in a gap the stop can fill worse than planned.
- Exchange or network outages: while Binance or the bot is unreachable nothing can be placed, read or cancelled.
- Profit after fees: a target at 1R is gross; fees and funding are separate and can leave a small net result.
- That the exchange keeps to its documented behaviour. Several behaviours here are only "must be proven on demo".
- That no hand-opened position is closed in the leftover window (section 5).

## 15. Remaining risks, ranked

1. **A leftover `closePosition` order acting on a new position.** Window up to about 15 seconds when the check runs in the recovery loop, up to about 300 seconds when it only runs in the poll. Worst consequence: a position the customer opened by hand is closed. Mitigated, not removed. Reduced to seconds only by the user data stream.
2. **Two `closePosition` orders may not coexist, or may behave unexpectedly when one fills.** Not documented. The demo decides. If they cannot coexist the design does not ship.
3. **The conditional order limit** (-4045) is unknown. A target that occupies a slot can block a stop move or the profit lock silently.
4. **`_cleanup_stale` cancelling the target** if its id is not kept. Silent: the feature would look on and never fire. Covered by a mutation test.
5. **Market fill price at trigger.** Slippage or a gap can fill the target worse than 1R. No design removes it.
6. **workingType choice.** CONTRACT_PRICE can trigger on one odd trade; MARK_PRICE can miss a wick. The owner chooses, the demo shows the facts.
7. **The stop-cancelled-before-close window** in `execute_exit` (section 11), for every strategy exit. Not changed here. Separate card.
8. **Re-entry on the same signal after a take-profit close** unless the rule in section 10 ships with the feature. Today it re-enters at once (shown by test).
9. **Binance pages not re-read in this revision.** The quotes come from the card. Confirm them before approval.
10. **Placement failure.** The stop protects. Low money impact.

## Before approval

1. Open S1 and S2 in a browser and confirm the quotes above and the `triggerProtect`/`priceProtect` wording.
2. Run the demo script (after the implementation card) and attach its output to the approval.
3. Decide: workingType (section 2), the placement failure option (section 7), and whether the recovery loop may make one extra open-orders call per account per 15 seconds (section 5).

## Out of scope

Source code, tests, settings, a database migration, the user data stream, any change to the polled layer or to `execute_exit`, and any deploy or restart. The owner decides when and whether a later card implements this.
