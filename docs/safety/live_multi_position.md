# Live multi-position (B7)

Status: on a branch (stacked on the live Donchian PR), not merged, not deployed. Ships OFF (`LIVE_MULTI_POSITION`, default off). CLAUDE-RUN against a FAKE exchange (one fake per pair).

## Switch OFF
Identical to today: a live account holds one non-terminal trade, whatever its `live_slots` says (a test sets 3 slots with the switch off and sees one trade). The recovery path for an unexpected second live trade is unchanged.

## Switch ON
* **Slots:** each account has its own `live_slots` (1 to 3, empty = 1), set by the customer on the Trading tab of Bot Settings (only shown when the service offers it). `live_multi.slot_cap` clamps it; the hard maximum is 3.
* **One per pair, one entry per cycle:** the pairs are the account's pair plus its owner-set `pair_list` (the same list paper multi-trade uses). Each cycle every open live trade is reconciled and managed with ITS strategy's rules (EMA opposite crossover; RSI target, RSI line, time stop; Donchian channel exit and trailing stop). Then at most ONE new entry, if a slot is free, on a pair with no open trade, in the priority **Donchian, then EMA, then RSI**; a strategy that is refused falls through to the next.
* **Every entry** goes through the same `_maybe_enter` and `lifecycle.open_live_trade` as a single-slot entry: kill switch, the daily dollar limit and the 50% total stop (both are account equity measures and already cover all trades and strategies together), strategy guards (the portfolio guard now counts the account's slots), pre-entry protection check, leverage cap, risk per trade, protective stop placed and verified.
* **Shared capital:** a second or third trade is sized from the trading capital the open trades have not already used (position value / leverage cap on Futures, / 1 on Spot). No capital left: refused (`live_free_capital_short`).
* **Open-risk cap (owner decision, 29 Nov 2026: three trades' worth of per-trade risk):** for a second or third trade the sum of the open risk of every open trade at its CURRENT stop (quantity x distance to the stop, so a trailed stop lowers it) plus the new trade's risk must be within (a) the cap and (b) the customer's daily dollar limit (when `ACCOUNT_DAILY_LOSS_LIMIT` is on), so that all stops hit together cannot lose more than the daily limit allows. **The cap is `max(LIVE_TOTAL_RISK_CAP_PCT, the account's own risk_pct x its slots)`, never above 100** (the same shape as `multi_trade.open_risk_cap`; `LIVE_TOTAL_RISK_CAP_PCT` of 0 still means no percent cap): an account at 2 percent risk with 3 slots has a cap of 6 percent, one at 1 percent has 3 percent (the setting), one at 0.5 percent has 3 percent. All in percent of the trading capital; no balance is read. It used to be a fixed 3 percent, which refused a second 2-percent trade. Refusals: `live_total_open_risk_cap`, `live_open_risk_above_daily_limit`. The first trade is judged by the existing rules only. Because a trade risks at most the account's own percent, the percent cap now only bites when the open trades together risk more than the account's setting allows (for example after the customer lowers the setting with trades open); the daily dollar limit is the binding rule otherwise.
* **Auto Select** trades one pair at a time: the API refuses more than one slot while Auto Select is on, and Auto Select while more than one slot is set. Slots do not change the pair of an open trade.
* Lowering `live_slots` never closes a trade; it only stops new entries until fewer are open.

## Database rule
The audit-B1 index "one non-terminal live trade per account" would forbid a second slot. Migration `d9b5f7c2e4a6` replaces it with the same rule per slot: `trades.live_slot` (every live trade has one; existing live rows backfilled to 0; a live row without one takes 0) and the unique index `uq_trades_live_slot (account_id, live_slot)` over non-terminal live rows. With the switch off every live trade takes slot 0, which is the old rule. The upgrade and the downgrade both REFUSE, changing nothing, if an account holds more than one non-terminal live trade.

## Migrations
`c8a4e6b1d3f5` (`trading_accounts.live_slots`, nullable int) then `d9b5f7c2e4a6` (above). Additive in effect, reversible (see the refusal rule), not run.

## Owner steps and rollback
Backup, restart gate (exit 0 means no live trade is open, which also satisfies the migration), `alembic upgrade head`, deploy, restart; set the pair list for the account (`pair_list`), then `LIVE_MULTI_POSITION=true` and the customer sets the slots. Rollback: set `live_slots` back to 1 or remove the switch and restart; open trades keep being managed one by one (the existing recovery path). `alembic downgrade b7f3d5a9c2e4` needs at most one open live trade per account.


## Choosing the extra pairs (customer pair list)

While `LIVE_MULTI_POSITION` is on and the account has more than one open trade, the customer chooses the extra pairs on the Trading tab (`pair_list` on `PATCH /api/account`). The list is stored in the same
`pair_list` column the bot already reads (`live_multi.live_pairs`: main pair first, then the list, at most 3, no duplicates). With the switch off the request is refused (409) and the two new account fields
(`live_pair_list`, `live_open_risk_cap_pct`) are `null`, as before.

The server refuses, and changes nothing, when: more than slots minus 1 pairs are sent; a pair is repeated or is the main pair; a pair is not one the service offers for the market (and, with the Futures
pair catalog on, not listed or too small for the capital: the same check a single pair uses; with `SMALL_CAPITAL_PAIRS` on, the small-capital minimum too); pair selection is Auto Select; the account has one
open trade; or a pair that has an open trade would be dropped. Lowering the slots in the same request is read first, so the list is checked against the new number.

The open-risk cap (`LIVE_TOTAL_RISK_CAP_PCT`) is shown read only. It is a service setting; no request can change it. Whether the owner should be able to set it per customer is an open question for the owner
(see the pull request); it is not built.


## Owner decisions, 29 November 2026
* **Slots: 3 for every account.** One bot-wide setting, `LIVE_DEFAULT_SLOTS` (1 to 3, **default 1**, so shipping it changes nothing). It applies when an account's own `live_slots` is EMPTY; an account's own setting still wins. It is read in ONE helper, `live_multi.slots_for(account, settings)`, used by every reader (the cycle, the entry limits, the strategy guards, the account API, the setup advisor); a test fails if a reader decides from the raw column. With `LIVE_MULTI_POSITION` off every account holds one trade whatever the default says. An account on Auto Select keeps one slot (Auto Select trades one pair at a time, and the save check that refuses Auto Select with several slots is unchanged); the default does not make switching to Auto Select refuse.
* **Pairs: any pair the service offers.** Not built yet; see the next section.
* **Open-risk cap: three trades' worth of per-trade risk.** See the cap bullet above.
Nothing is switched on by this change. To use it the owner sets `LIVE_MULTI_POSITION=1` and `LIVE_DEFAULT_SLOTS=3` in the environment and restarts.

## Extra pairs today, and whether a bot-wide default is feasible (report only, not built)
* **How an account gets extra pairs.** `multi_trade.trading_pairs(account)` is the account's own `pair` first, then its `pair_list` column (comma separated, at most 3 pairs in all). `pair_list` is written only by the customer on the Trading tab (`PATCH /api/account`, checked by `_pair_list_problem`: switch on, Manual selection, at least 2 slots, at most slots minus 1 extra pairs, not the main pair, each pair allowed for the market and, with the pair expansion on, listed and affordable at the customer's capital, and no open trade left outside the new list). **An account with an empty `pair_list` trades only its own pair, so with 3 slots it still holds one trade** (one trade per pair).
* **Pairs the service offers on Futures.** Always: BTC/USDT, ETH/USDT, BNB/USDT, XRP/USDT. With `FUTURES_PAIR_EXPANSION` on: also SOL/USDT, DOGE/USDT, SUI/USDT, LINK/USDT, ADA/USDT, LTC/USDT. Ten in all (`config.SUPPORTED_PAIRS`, `FUTURES_EXTRA_PAIRS`).
* **A bot-level default list is feasible without any per-account case.** A setting such as `LIVE_DEFAULT_EXTRA_PAIRS` read in the one `live_pairs` helper: pairs of an account = its own pair, then its own `pair_list` if it has one, else the bot default, minus its own pair, at most slots minus 1, only pairs allowed for its market. The customer's own list on the Trading tab would still win.
* **What it would cost.** (1) A customer who wants NO extra pairs cannot say so with an empty list any more: a distinct stored value would be needed (and a migration-free way, for example a dash, plus a screen text). (2) The save-time checks (listed, affordable at the capital) would not have run for default pairs, so the entry path must refuse them quietly each round (it already checks filters and minimum size per entry) and the screens must say which pairs an account trades. (3) More exchange reads per round per account: every strategy reads candles on every pair (three strategies on three pairs is up to nine reads where one pair needs three), more request weight and a longer cycle; the first-round lock work (#132) removed the database side of that, not the exchange side. (4) Small accounts would be offered pairs they cannot afford (minimum notional); each refusal is logged and the account just trades fewer pairs. (5) Auto Select accounts keep one pair. None of this changes the customer's own choice.

## What Binance's documentation says, and what stays unverified
The documentation pages (developers.binance.com: general info and rate limits, change margin type, new order, FAQ) could **not be read** from the build environment: the host answers with an empty HTTP 202 (a bot challenge), which is not bypassed. So nothing below is quoted from the documentation.
* **From the code in the repository:** the margin type is a per-symbol setting on Binance (ccxt 4.5.88 lists a `marginType` call per symbol, weight 1); a second `closePosition` stop in the same direction is refused with code -4130 "An open stop or take profit order with GTE and closePosition in the direction is existing" (journal and the check script of #128); the response header `x-mbx-used-weight-1m` exists on Binance responses (the research code already reads it); ccxt's own sample of the exchange information lists the filters `MAX_NUM_ORDERS` and `MAX_NUM_ALGO_ORDERS` (the sample is for Spot, with 200 and 5), so a per-symbol limit on resting conditional orders exists; its Futures value is **unverified**.
* **Demo run, 11 Dec 2026 (details in the next section). Each item below names its result on the Binance Futures DEMO system or stays marked unverified. Nothing here is proven for the real exchange.**
  * Isolated margin held per symbol with several USDT-M positions open: the margin type read back as isolated on each of the three pairs after each step. Each position's own margin and liquidation price were **not** read, so "none sharing a liquidation price" stays **unverified**.
  * Margin set to isolated on a pair that already has an open position or order: **unverified**. The script only starts on flat pairs, and the bot's entry checks still refuse non-isolated, so an account must be isolated before it trades.
  * Available balance dropping by about each position's initial margin: on the demo each step dropped the available balance (2.60402399, then 0.44535366, then 0.30713761 USDT), by roughly the position value divided by 20 each time. The output does not state the demo account's leverage.
  * The -4130 refusal, per symbol or per account: on the demo no -4130 appeared. Three symbols each rested one `closePosition` stop (resting stops 1, then 2, then 3), so the refusal was not per account in this run.
  * Number of resting stops per symbol and per account: the demo showed one per symbol and three in total. The maximum number of resting conditional orders per account on the real exchange is **unverified** (an earlier demo meter found a limit of 100 on the demo).
  * Request weight: the used weight per minute read 171, 209, 247 and 285 at the four steps, and 21 after the partial close (the weight window had reset). A bot cycle that reads three pairs and places three entries and three stops was **not** run, so its weight and order counts stay **unverified**.
  * What happens to a resting `closePosition` stop when a partial reduceOnly order shrinks a position: all three stops were still resting afterwards. The quantity the ETH stop then covers was not read back (a `closePosition` order carries no quantity), so that stays **unverified**.
  * Everything the demo system does differently from production: **unverified**.
* **Also unverified:** profit, and any behaviour on a real account. The fake exchange of the tests has its own balance per pair and proves control flow only.

## Demo run result, 11 Dec 2026 (ops/testnet/check_multi_position.py, owner-run, Binance Futures DEMO only)
What the output of that run shows, and nothing more. It is a result on the demo system. It proves nothing for the real exchange.

Run: pairs ETH/USDT, BNB/USDT and XRP/USDT, one long each (0.036 ETH, 0.02 BNB, 8.2 XRP), isolated margin set on each pair while it was flat, one `closePosition` stop 3 percent below on each, then `--partial`: a reduceOnly market order closed half of the ETH position (0.036 to 0.018). The script finished clean: every pair flat, nothing resting.

| Fact | Output |
|---|---|
| Margin read back after each step | ETH/USDT=isolated, then plus BNB/USDT=isolated, then plus XRP/USDT=isolated |
| Stops read back resting | kind `stop_market_close` on each: ETH stop 1401.29, BNB 430.49, XRP 0.7455 |
| -4130 refusal | none. Three symbols each rested one `closePosition` stop, so the refusal was not per account in this run |
| Resting stops after each stop | 1, then 2, then 3 |
| Resting regular orders | 0 throughout |
| Available balance | 4534.27955170 before; 4531.67552771 after ETH; 4531.23017405 after BNB; 4530.92303644 after XRP |
| Used request weight per minute at each step | 171, 209, 247, 285; after the partial 21 (the weight window had reset) |
| After the partial reduceOnly on ETH (position 0.018) | resting stops still 3 |
| Final | all three pairs flat, orders resting 0 |

Each balance step dropped by roughly the position value divided by 20. The output does not state the demo account's leverage, so none is stated here.

Still unverified, and to stay marked so:
* The quantity the ETH stop covers after the partial close. It is a `closePosition` order and no quantity was read back.
* Isolated margin set on a pair that already has an open position or order. The script only starts on flat pairs.
* The maximum number of resting conditional orders per account on the real exchange (an earlier demo meter found a limit of 100 on the demo).
* Everything the demo does differently from production.
* Profit.
