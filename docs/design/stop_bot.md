# Customer "Stop bot": design

Status: design only. No product code, no test, no migration is part of this change. Nothing here is built, deployed or enabled.
Written against main `467a17c`. Every file and line cited below was read in that tree; where something was not checked the text says "not verified".

## What this proposes, in one page

| Question | Decision |
|---|---|
| One action or two | One route, one dialog, two choices. "Stop bot" (no new trades; an open trade keeps its stop and take-profit and the bot keeps managing it) and "Stop and close open trade" (the same, plus the open trade is closed). Recommended (section 1). |
| Where the close runs | Never in the API route (it has no venue). The route records a request on the account; the reconcile path that already runs every 15 seconds calls `lifecycle.execute_exit` (section 2). |
| How new entries stop | The route clears `bot_started_at`. `onboarding.resolve_trading_mode` then returns PAPER, so no live entry is possible by the existing fifth gate (section 2, section 6). |
| New close reason | `manual_stop` (section 3). |
| Delay the customer sees | Usually 15 to 30 seconds. Not strictly bounded when the account's main cycle is slow (section 2). |
| Things the build must change that are easy to miss | The dashboard and `runtime_status` both treat "not started" as "no trade" (section 2, "Screens that break if nothing else changes"); strategy guards would count a customer close as a strategy loss (section 3). |

## 0. What is in main today (verified)

* A customer can only start. `POST /api/account/start-bot` (`start_bot_route`, `src/mba_bot/api/routers/account.py:710-758`) sets `account.bot_started_at` (line 757). Nothing in the API clears it except the credential downgrade at `account.py:638`.
* `bot_started_at` is the fifth live gate: `onboarding.resolve_trading_mode` returns PAPER when it is None (`src/mba_bot/onboarding.py:189-190`).
* An open trade is managed by its own flags, not by the mode computed this cycle (`src/mba_bot/trader.py:143-160`): `effective_is_paper` and `effective_is_demo` come from the open trades, so clearing `bot_started_at` does not move an open live trade onto paper credentials. The live branch runs at `trader.py:198-203`.
* `lifecycle.execute_exit(ctx, trade, *, reason, emergency=False, price_hint=None)` (`src/mba_bot/lifecycle.py:1062-1065`) is the only path that closes live exposure and returns `closed`, `busy` or `deferred`. It needs a `LiveContext` (session, account, venue, settings, notifier, now; `lifecycle.py:103-113`). The only builder of that context for an existing trade is `trader._manage_live_trade` (`trader.py:2460-2478`), which runs inside a scheduler cycle.
* The operator controls do not close positions: the kill switch blocks new live entries only (`docs/safety/kill_switch.md`, "What it does"); admin `pause_bot` sets `is_active` False (`src/mba_bot/admin_actions.py:53-59`).
* A manual close in the Binance app is booked as `externally_closed` at the next reconcile (`lifecycle.py:1442`, `1489`, `1499`).

## 1. Two actions or one

Options weighed:

* **A. Stop only.** Safe and small, but a customer with a losing trade who wants out must still go to the Binance app, which produces `externally_closed` and an unclear history.
* **B. Stop and close only.** Forces a close the customer may not want, so a customer who only wants "no more trades" must give up a running trade.
* **C. One route and one dialog with two choices (recommended).** `POST /api/account/stop-bot` with `{confirm: true, close_open_trade: bool}`.
  * `close_open_trade: false` is "Stop bot".
  * `close_open_trade: true` is "Stop and close open trade".
  * With no open trade the dialog offers only "Stop bot".
  * A customer who is already stopped and still has an open trade can send `close_open_trade: true` later. That is the same route; it only records the request (section 6).

Reasons for C: one auth path, one audit row type, one idempotency rule, and the dangerous choice is a separate, clearly worded button, not a default. What "Stop bot" means for the open trade is exactly what the code already does when the mode flips to PAPER with a live trade open: the stop and take-profit stay resting and the bot keeps managing the trade (`trader.py:198-203`, which also runs strategy exits and the take-profit layer for it). Not verified: how the strategy exits behave for a long time in that state; it is the same code path as a credential downgrade mid-trade, which the comment at `trader.py:143-157` describes.

## 2. Where the close runs

### Why not in the route

The route has no exchange client or venue, and the credentials are decrypted only inside the scheduler path (`trader._resolve_credentials`, `trader.py:880`; `_recovery_client`, `trader.py:2481-2500`). Building a client in a request handler would add a second place that can send a close order, which `lifecycle.py:1062-1066` forbids by design ("the ONLY path"). So the route records intent and the scheduler acts.

### What the route writes

One transaction, same session style as `start_bot_route` (`get_db` yields a `session_scope`, `src/mba_bot/api/deps.py:25-27`):

1. `account.bot_started_at = None` (new entries are impossible from the next cycle, by the existing gate).
2. If `close_open_trade` is true and the account has a non-terminal non-paper trade: `account.stop_close_requested_at = now` (only if it is still None).
3. One audit row (section 7).

New schema, both unverified as to deploy order and both needing one Alembic revision whose `down_revision` is the current head `a7d3c9e1b5f2` (read from `alembic heads` in this tree):

* column `trading_accounts.stop_close_requested_at` (DateTime with timezone, nullable). The name is new: grep found no `stop_requested`, `close_requested` or `manual_stop` anywhere in `src`, `frontend/src`, `alembic`, `tests` or `docs`.
* table for the audit row (section 7).

A column on the account, not the trade, because one account has at most one live trade today and several when `LIVE_MULTI_POSITION` is on (section 5); the request means "close what this account holds" and must survive a trade that is still `pending` when the button is pressed. Existing tables are created by `create_all` only when missing, so an added column needs the migration to be applied before the new code runs. Not verified: how the owner's deploy script orders migrations and the restart (the kill switch doc, `docs/safety/kill_switch.md` "Rollout", describes a different case: a new table, which `init_db` can create).

### Who acts on the request

There are two loops (`src/mba_bot/scheduler.py`):

| Loop | Interval | Skips an account when | Source |
|---|---|---|---|
| Main poll round, `process_account` | `POLL_INTERVAL_SECONDS`, default 300 s | `is_active` is False (`scheduler.py:109`, `require_active=True` at `scheduler.py:180`) | `config.py:655`, `scheduler.py:408-418` |
| Fast recovery loop, `reconcile_account` | `RECOVERY_INTERVAL_SECONDS`, default 15 s | never for inactive (`require_active=False`, `scheduler.py:265-268`) | `config.py:342`, `config.py:698`, `scheduler.py:344-351` |

Both reach the same function for a live trade: `trader._manage_live_trade` calls `lifecycle.reconcile_trade` (`trader.py:2477`); the single-trade path calls `_manage_live_trade` at `trader.py:203`, the multi path at `trader.py:2120`, the recovery path at `trader.py:2547`. Both take the same per-account lock (`scheduler.py:42-45`, `_recover_one` at `scheduler.py:263`). So the hook belongs in `reconcile_trade`, and that gives one code path for every account and both loops.

**Hook (to build).** In `lifecycle.reconcile_trade` (`lifecycle.py:1410`), after the terminal check and the `pending` and `protecting` branches, for a trade in `open` or `attention`: if `ctx.account.stop_close_requested_at` is set, call `execute_exit(ctx, trade, reason=MANUAL_STOP)` and return. A trade already in `closing` is finished by the existing branch (`lifecycle.py:1427-1433`), which reuses the stored `close_reason` (`lifecycle.py:1077`, `1430`).

**Recovery selection (to build).** `scheduler.recover_once` (`scheduler.py:271-295`) selects only accounts whose trades are not healthy and protected, plus exchange-target accounts. A healthy open trade with a close request would not be visited. The selection needs one more clause: accounts with `stop_close_requested_at` not null. The account query stays read-only like the others.

**Clearing the request (to build).** When `reconcile_account` finds no non-terminal non-paper trade (`trader.py:2522-2526` returns early today), it sets `stop_close_requested_at = None` first. Because flagged accounts are in the selection, a flag cannot outlive the trade.

### Delay the customer sees

* Typical: the next recovery tick (up to 15 s, `config.py:342`) plus the exit itself (cancel the stop, read the position, one market order, read fills and fees). I estimate 15 to 30 s. Not verified on a running service; the demo plan measures it (section 8).
* A recovery pass for an account waits for that account's lock with no timeout (`scheduler.py:263`). The main round holds it for the account's cycle, and each round has a 120 s watchdog (`config.py:361`, `config.py:702`), but a cycle that outlives the watchdog is kept running, not cancelled (`scheduler.py:47-49`, `_stragglers`). So the worst case is about 15 s plus the length of that cycle plus the exit, and I cannot state a hard upper bound. Not verified.
* If the recovery loop itself is dead, the main round (300 s) carries the same hook, so the worst case without it is about 5 minutes plus lock wait. `run_forever` supervises the recovery loop (`scheduler.py:435-446`).

### What the UI shows while the request is pending

Server side, `AccountOut` gains two read-only fields (names unverified until built): `stop_close_requested_at` and `has_open_live_trade`. Screens:

* After "Stop bot" with a trade open: "Bot stopped. No new trades. Your open BTCUSDT trade is still protected by its stop and take-profit." plus the same "Stop and close open trade" button.
* After "Stop and close": "Closing your trade. This usually takes under a minute. You will get a message when it is closed." The button is disabled. When `runtime_status` is `attention` the existing attention banner (`frontend/src/components/BotStatusCard.jsx:13`, `:96`) appears as today.
* After the close: the existing Start Bot screen.

### Screens that break if nothing else changes (found while reading)

* `runtime_status` is computed in `_to_account_out` (`account.py:149-171`). The `not_started` branch (`account.py:155-156`) comes before the `attention` and `trade_open` branches (`account.py:160-169`). After Stop with a trade open the status would read `not_started` and hide an ATTENTION position. The build must test for an open live trade before `not_started`, and use a new value such as `stopping` while a request is pending.
* `DashboardRouter` picks the screen from `account.mode` (`frontend/src/pages/DashboardRouter.jsx:56-72`). `mode` is `resolve_trading_mode(...)` (`account.py:182`, `state.mode.value`), which is `paper` after Stop, so the router would show "Start Your Bot" and hide a live trade that is still open. The router needs `has_open_live_trade` as a reason to show the live dashboard. Not verified: whether the Positions page (`frontend/src/pages/Positions.jsx`, not opened) shows the live trade while `mode` is `paper`.
* Paper trading resumes on a stopped account (PAPER is what an unstarted account does, `onboarding.py:189-190`). That is today's behaviour for an account that has not started; it is a wording question for the owner (section 9).

## 3. Close reason

New value: `manual_stop`. It is 11 characters; `trades.close_reason` is `String(50)` (`src/mba_bot/models.py:377`).

**Where it is validated: nowhere today.** `close_reason` is a free string with no enum or check constraint (`models.py:377`; baseline migration `alembic/versions/4317105262e4_baseline_schema.py:78`). Reasons are bare strings, apart from the protection ones in `src/mba_bot/protection_guard.py:25-35` and `exchange_target.py:31-33`. The build adds one constant (for example `MANUAL_STOP = "manual_stop"` next to `ATTN_*` in `lifecycle.py`) and a test that pins the list of known reasons.

`execute_exit` may record another reason than the one passed. It overwrites `reason` with `exchange_stop_triggered` when the stop had already filled (`lifecycle.py:1209-1210`), it keeps an earlier stored reason when the trade was already `closing` (`lifecycle.py:1077`), and reconcile can book `externally_closed` or a take-profit reason when the position is already gone (`lifecycle.py:1440-1446`). All of these end the request the same way (section 4); the history then shows what really closed the trade.

Every place that lists or maps close reasons (grep of `src`, `frontend/src`, `alembic`, `docs` for `close_reason`, `externally_closed`, `exchange_stop_triggered`, `crossover_exit`):

| Place | What it does with a reason | Change for `manual_stop` |
|---|---|---|
| `frontend/src/constants.js:29-52` `closeReasonLabel` | customer wording; unknown reasons show "Signal exit" | add a case: "Closed by you" (without it a manual close would read "Signal exit", which is wrong) |
| `frontend/src/lib/constants.test.js` | pins the labels | add a case |
| `frontend/src/pages/TradeHistory.jsx:106`, `:126` | call `closeReasonLabel` | none beyond the label |
| `src/mba_bot/lifecycle.py:1216-1231` (`_record_exit` label dict, the Telegram text) | unknown reasons print "closed" | add `"manual_stop": "closed at your request"` |
| `src/mba_bot/lifecycle.py:1013` (`finalize_exchange_close` label dict) | used only for exchange-side closes (callers at `lifecycle.py:692`, `1479`, `1489`, `1499`, `exchange_target.py`) | none: `manual_stop` goes through `execute_exit`, not this function |
| `src/mba_bot/trader.py:2394`, `:2403` | paper close text prints the raw code | none: paper trades are not closed by this feature |
| `src/mba_bot/strategy_guards.py:45`, `:107` | `INCIDENT_REASONS` are skipped when guards count recent results; every other closed trade counts toward consecutive losses and expectancy | decide, then add `manual_stop` to the skipped set (recommended: a customer's own close is not a strategy result). Not verified how many guards react to it today. |
| `src/mba_bot/strategy_guard_rules.py:22` `STOP_REASON = "stop_loss"` | counts stop-outs for the cooldown | none |
| `src/mba_bot/paper_replay.py:143-144` | compares reasons for paper replay | none (paper only) |
| `src/mba_bot/api/schemas.py:423` | returns the raw code to the frontend | none |
| `src/mba_bot/statement.py:17`, `:58` | statement column, raw code through `safe_text` | none; the raw word `manual_stop` appears in exports. Decide whether exports should keep raw codes (they do for every other reason today). |
| `src/mba_bot/paper_export.py:22`, `:45` | export column, raw code | none |
| `src/mba_bot/data_requests.py:27` | data export field list | none |
| `src/mba_bot/protection_guard.py:25-35`, `:48` | counts emergency-exit reasons per window | none |
| `src/mba_bot/exchange_target.py:31-33`, `:520` | target reasons | none |
| `docs/safety/pre_entry_protection_check.md:143-154`, `:216` | documents reason classes and `closeReasonLabel` | add one line |

The daily loss limit does not read close reasons: it works from equity samples (`src/mba_bot/account_loss.py:97-110`, `:124`). A realised loss from a manual close is therefore counted through equity like any other. Not verified end to end.

## 4. What must be true at the end

For a trade closed by `manual_stop`, the build's tests assert all of these:

1. No resting stop. `execute_exit` cancels the protective order first (`lifecycle.py:1079-1092`) and `_record_exit` then clears every bot-prefixed order on the symbol (`lifecycle.py:1023-1062`, called at `lifecycle.py:1214`).
2. No resting take-profit order. The same sweep removes an exchange-held target; for a trade that owned one, it reads the book back and keeps sweeping for a few minutes if an order is still listed (`lifecycle.py:1036-1060`, `exchange_target.sweep_leftovers`).
3. No position. `execute_exit` reads the exchange position or free base, floors to the lot step, sends the exit, and reads back what is left (`lifecycle.py:1093-1171`).
4. `bot_started_at` is None (cleared by the route, section 2).
5. The trade row is `closed` with `exit_price` as the volume-weighted average of the exit fills and the fees from fills (`lifecycle.py:947-1000`); a price assumed from a fallback has no fee claimed (`lifecycle.py:965-969`).
6. One message to the customer, from `_notify` in `_record_exit` (`lifecycle.py:1232-1236`). `_notify` sends nothing when no target is linked (`lifecycle.py:207-215`).
7. `stop_close_requested_at` is None again.

Outcomes of `execute_exit`:

* `closed`: the above.
* `busy`: another worker holds the trade (the compare-and-set to `closing` lost, `lifecycle.py:1073-1076`). The request stays; the next pass (15 s) tries again.
* `deferred`: the exit could not finish safely now. The trade stays `closing` (or `attention`), the reconcile branch at `lifecycle.py:1427-1433` retries it each pass and marks ATTENTION `exit_failed` if it is still deferred. The request stays. After `MAX_EXIT_ATTEMPTS = 5` failed exit orders (`lifecycle.py:80`, `1123-1125`) the trade is in ATTENTION and the loop cannot finish it alone: the customer already got the ATTENTION message once (`mark_attention`, `lifecycle.py:886-904`, alerts only on the first episode). The UI shows "needs attention; check Binance". Not verified: how `exit_attempt` is reset once the cause clears.
* ATTENTION states: `execute_exit` accepts a trade in ATTENTION (`lifecycle.py:1072`), so the hook also fires there. Side mismatch returns `deferred` without an order (`lifecycle.py:1098-1100`); nothing is sent and the owner-facing alert is the existing one.
* Futures: the exit is a market order with `reduceOnly` (`src/mba_bot/venue.py:1128-1138`); a failed cancel of the stop is tolerated because `reduceOnly` makes the exit safe (`lifecycle.py:1091`).
* Spot: a market sell of the floored base quantity (`venue.py:870-876`), never more than the bot's own unsold quantity and the free base (`lifecycle.py:1103-1105`, `1117-1171`), so the customer's own coins are not sold. A stop whose cancel cannot be confirmed returns `deferred` instead of selling on top of it (`lifecycle.py:1085-1090`). A remainder below the market minimum quantity is treated as closed (`lifecycle.py:1110-1116`); the minimum notional value is not checked there. Not verified: quote rounding and minimum notional on real Spot pairs.
* A request that arrives while the trade is `pending` (entry order sent, fill not confirmed): `reconcile_trade` goes to `_reconcile_pending` (`lifecycle.py:1507`), which resolves the entry or voids it after `entry_unknown_void_after_seconds`. The hook does nothing for `pending`; the next pass after the trade is `open` or `protecting` closes it. If the entry order is found filled the customer ends flat; if it is void, no position exists and the request is cleared. `execute_exit` itself refuses a `pending` trade with `busy` (`lifecycle.py:1075-1076`). The entry that is already in flight completes first, the same worst case the kill switch accepts ("an entry whose first order is already in flight completes", `docs/safety/kill_switch.md`).
* A request while the trade is `protecting` (position exists, stop not yet verified): the hook runs `execute_exit` straight away; `_cas` accepts `protecting` (`lifecycle.py:1072-1073`). Closing a position whose stop is not confirmed removes the risk sooner than waiting. Not verified on the demo.

## 5. Interaction with other controls

* **Reconcile and `externally_closed`.** If the customer closes in the Binance app first, reconcile books `externally_closed` (`lifecycle.py:1442`, `1489`, `1499`), the account has no live trade, and the request is cleared by the rule in section 2. No second order is sent.
* **Kill switch.** Engaged: no new live entries, protection and exits keep running (`docs/safety/kill_switch.md`, "What it does"). Stop is allowed and unaffected; the hook is not an entry and the kill switch is not checked on it. Not verified in code: the kill switch checks are entry-only, as that document states.
* **Admin pause (`is_active` False).** The main round skips the account (`scheduler.py:109`), the recovery loop does not (`scheduler.py:265-268`), so the close still runs through the recovery loop, up to 15 s. The `list_active_accounts` docstring (`src/mba_bot/db.py:98-110`) says an inactive account with an open trade is still run by `process_account`; the guard at `scheduler.py:109` says otherwise. This design relies on the recovery loop only. Not verified: which of the two the docstring reflects at runtime.
* **Daily loss limit and total loss stop.** Both block entries only and "Open positions keep their protective stops and exits" (`src/mba_bot/account_loss.py:5`, `:36`, `:44`, `:179`; `trader.py:476-478`). A pause does not stop a requested close.
* **Subscription expiry.** `is_entitled` decides only new live entries and "nothing here closes, cancels or touches a position" (`src/mba_bot/billing/entitlement.py:21-24`). Stop and the close must not be gated on payment, eligibility or a credential check: `start_bot_route` has those gates (`account.py:723-758`) and the stop route must have none of them.
* **Withdrawal-blocked credential.** An open position keeps being managed for risk reduction only (`trader.py:180-186`, `:2539-2543`), and the exit is `reduceOnly` or a sell of the bot's own quantity. The stop route must work with `withdrawal_blocked_at` set. Not verified on the demo.
* **Credential, pair, market and demo-switch changes.** They already refuse while a trade is open (`_require_no_open_trade`, `account.py:258-271`, used at `422`, `612`, `698`, `798`, `839`, `845`, `858`). A pending close keeps them blocked until the trade is closed, which is right.
* **`LIVE_MULTI_POSITION`** (off by default, `config.py:453`, `:745`). A live account then holds up to `live_slots` trades (`src/mba_bot/live_multi.py:20-52`). The request is per account, and `reconcile_account` walks every non-terminal non-paper trade (`trader.py:2522-2531`, `2547`), as does `_process_live_multi` (`trader.py:2114-2122`). So the hook closes all of them, each through `execute_exit`, one trade per call. Rules: the request is cleared only when no live trade remains; a trade still `pending` is closed on a later pass; "Stop bot" without close leaves all trades managed. The confirmation text names the count: "close 2 open trades". Not verified: ordering when two closes are `deferred` for different reasons.
* **Demo trades.** `reconcile_account` selects every non-paper trade, including demo ones (`trader.py:2522`), and builds the demo client per trade (`trader.py:2524-2531`). A demo account's `bot_started_at` is already None (`onboarding.py:175`), so for demo "Stop and close" is only the close. Paper trades are not closed by this feature.

## 6. Restart and idempotency

* To start again the customer presses Start Bot. All existing gates stay: paid, eligible, mainnet credential, live trading enabled, capital set, not already started, not in demo, `_require_no_open_trade`, daily loss limit set (`account.py:723-757`). While a trade is still open or a close is pending, Start is refused by `_require_no_open_trade` (`account.py:752`). Start also clears `stop_close_requested_at`, a defensive step for a flag left by a crash.
* `live_notified_at` is already set, so the "now live" message is not sent again (`trader.py:134`).
* Stop is idempotent:
  * Stop with `bot_started_at` already None: 200, no state change, no audit row.
  * `close_open_trade` with a request already pending: 200, the original `stop_close_requested_at` is kept.
  * `close_open_trade` with no open live trade: 200, nothing is recorded, the response says there is nothing to close.
  * A double click cannot create two closes: the compare-and-set in `execute_exit` (`lifecycle.py:1073`) and the deterministic exit order id (`lifecycle.py:1126-1130`) make a repeated exit harmless even if the request were written twice.

## 7. Abuse and safety

* **Auth.** Same dependencies as the other account routes: `require_legal_acceptance` (`src/mba_bot/api/deps.py:54-80`, which includes `get_current_customer`, cookie session, `deps.py:30-37`) and `_require_account`. A body `confirm: true` as `StartBotRequest` does (`api/schemas.py:308-315`).
* **CSRF.** The session cookie is `SameSite=None` and `Secure` because the frontend is on another domain (`api/routers/auth.py:70-85`). The origin check that protects unsafe methods is `CSRF_ORIGIN_CHECK`, default off (`config.py:612`, `:713`, `api/app.py:111-112`, `api/browser_guards.py:25-40`). Not verified: whether production has it on. The build should not ship Stop without confirming it is on, since a forged Stop with `close_open_trade` closes a position.
* **Rate limit.** The global middleware exists but is off by default (`config.py:605-607`, `api/app.py:107-110`). Recommended: a per-customer sliding window on this route using `SlidingWindowLimiter` (`api/ratelimit.py:21-36`, used the same way at `api/routers/billing.py:176`, `:215`), for example 5 calls per minute. The value is a proposal.
* **Audit.** There is no customer-facing audit table: `AdminAudit` and `AdminChange` are for admin actions (`models.py:821-835`, `861-877`). Add a small append-only table, for example `account_stop_events` (name unverified): id, account id, time, action (`stop` or `stop_close`), whether a live trade was open, trade id or none. No keys, no balances, no email.
* **Confirmation dialog.** Plain wording, in this order:
  * Stop bot: "Stop the bot? It will place no new trades. Your open trade keeps its stop-loss and take-profit and the bot keeps managing it until it ends."
  * Stop and close: "Stop the bot and close your open trade now? The trade is closed at the market price. This can lock in a loss, and Binance fees apply. This cannot be undone."
  * Buttons named for the action ("Stop bot", "Stop and close trade"), not "OK"; "Cancel" is the default focus.
* **Double click.** The frontend disables the button on the first click (as `StartBot.jsx:19`, `:105` does with `starting`); the server side is covered by section 6.

## 8. Test plan

All unit tests run on `tests/fake_binance.py` (`FakeBinance`: Spot and Futures, injectable faults through `fail(...)`, `partially_fill_stop`, `fill_stop_fully`, `externally_close_position`, `market_orders`), with `tests/helpers_live.py` `FakeNotifier`. The model is `tests/test_protective_lifecycle.py`. Names below are descriptions, not existing tests.

**Unit tests (each on Futures and Spot unless stated):**

1. Route: Stop clears `bot_started_at`; with a trade open and `close_open_trade` it sets the request; with no trade it sets nothing; a second call changes nothing and writes no second audit row.
2. Route: works with `has_paid` False, an expired subscription, `withdrawal_blocked_at` set, `is_active` False and the kill switch engaged.
3. Entries: after Stop, a signal that would have opened a live trade opens none (all strategy paths).
4. Stop without close: the trade stays `open`, stop and target still resting, still managed.
5. Stop and close, healthy trade: closes with `manual_stop`, no bot orders on the book, position flat, `exit_price` and fees from fills, one message, request cleared.
6. Close with the target resting (`exchange_take_profit` on): the target is cancelled and read back.
7. `busy`: another worker holds the trade; request stays; next pass closes.
8. `deferred` (exit rejected once, fill unreadable, side mismatch, Spot stop cancel unconfirmed): request stays; retries; ATTENTION raised once only.
9. Request while `pending`: waits; closes after the fill; when the entry is not found and voided, the request clears with no order.
10. Request while `protecting`: closes without waiting.
11. Stop fires before the close: reason is `exchange_stop_triggered`, request cleared, no second order.
12. Customer closes in the Binance app first: `externally_closed`, request cleared, no order.
13. Restart in the middle of a close (trade `closing`, process restarted): `recover_once(include_healthy=True)` finishes it.
14. `LIVE_MULTI_POSITION` on, 2 trades: both closed, request cleared only after both, one message each.
15. Start Bot refused while a trade is open or a close is pending; allowed after; clears a stale flag.
16. Strategy guards: a `manual_stop` loss does not count toward a pause.
17. `runtime_status` is `attention` (not `not_started`) for a stopped account with an ATTENTION trade; the router shows the live dashboard.
18. Frontend: `closeReasonLabel("manual_stop")` is "Closed by you"; the dialog texts; the button is disabled while pending.
19. Selection: `recover_once` visits an account with only a close request.

**Mutants the reviewer should run (each must fail at least one test above):**

1. The route does not clear `bot_started_at` (test 3).
2. The route calls `execute_exit` directly, or the hook calls `venue.place_exit` without `execute_exit` (tests 5, 7 and a source-level pin).
3. The hook's status filter also fires for `pending` (test 9).
4. The request is cleared before `execute_exit` returns `closed` (tests 8, 13).
5. The request is cleared when `execute_exit` returns `deferred` (test 8).
6. The hook closes only the first trade in the list (test 14).
7. `manual_stop` is replaced by `crossover_exit` (tests 5, 18).
8. The sweep in `_record_exit` is skipped for a manual close (tests 5, 6).
9. The route requires `has_paid` or an eligible account (test 2).
10. A second Stop call writes a second audit row or returns 409 (test 1).
11. The recovery selection ignores the request (test 19).
12. `manual_stop` is not excluded from strategy guard results (test 16).
13. `runtime_status` keeps the `not_started` branch first (test 17).

**Demo-account run plan.** Owner-run, Binance Futures DEMO only, never mainnet, using the existing isolated helper `ops/testnet/isolated_demo.py` (`setup`, `run`, `force-entry`, `watch`, `status`, `cleanup`; its own folder, database and lock file). No key is typed into a chat or a file by this change. The helper needs one new command that calls the same service function the route calls (not a copy), for example `request-stop [--close]`; that is build work and is not designed in detail here.

*Does the plan need a flat account?* No. It needs the chosen pair flat with no bot orders. Both the position read and the open-orders read are per symbol (`venue.py:923-927`, `:866-868`), the isolated helper's cleanup is per symbol (`isolated_demo.py:535-536`), and the demo path skips the account-level loss checks (`trader.py:402`, `_account_loss_blocks` is called only when `not is_demo`, `trader.py:1202`). The pair is **BNB/USDT**, the helper's default (`isolated_demo.py:957`). It is never BTC/USDT, so the old BTCUSDT long (0.0121 BTC, entry 82,372.40, which the Binance app refuses to close with "0.0121 BTC ReduceOnly Order is rejected") is not touched, not read by the pair's venue, and not part of any check. Why the app refuses that close is not verified and is outside this plan. Not verified: that the demo account's other positions never change the margin available to a BNB/USDT entry; if `force-entry` is declined for margin, report that instead of closing anything.

Exact checks, each ending with `status` and a read of open orders and positions on BNB/USDT only:

| # | Steps | Pass when |
|---|---|---|
| D0 | `setup --pair BNB/USDT`, `guard`, BNB/USDT flat and no bot orders | refused otherwise |
| D1 | `force-entry`, then `request-stop` without close | `bot_started_at` None (demo: already None), no new entry, trade stays `open`, one stop and (if enabled) one target still resting, trade still managed after two recovery ticks |
| D2 | `request-stop` again | no change, no second audit row |
| D3 | `request-stop --close` on that trade | within 60 s the trade is `closed`, `close_reason` `manual_stop`, position 0, zero bot orders (stop and target) on BNB/USDT, exit price and fees filled in, one message in the helper's output, request cleared |
| D4 | measure | time from the request to `closed`, from the log lines, recorded in the report |
| D5 | `force-entry`, then the customer-style close in the Binance Demo UI, then wait | `externally_closed`, request (if any) cleared, no extra order |
| D6 | `force-entry`, `request-stop --close`, restart the `run` process right after the request | the trade still closes, once |
| D7 | `cleanup` | BNB/USDT flat, no bot orders |
| D8 | final account read | BTCUSDT long unchanged (size and entry), nothing else open from this run |

Not testable on the demo and covered by unit tests only: `deferred` and ATTENTION paths, Spot quote rounding, `LIVE_MULTI_POSITION` with three pairs (the existing `check_multi_position.py` can be extended later), a request during `pending`.

## 9. Open questions for the owner

1. Wording: after Stop the app returns to the Start Bot screen and the bot keeps running paper signals, as for an account that never started. Is that acceptable, or do you want a separate "Stopped" screen and no paper trading until Start?
2. In the dialog with a trade open, which choice is the default focus? Recommended: neither; two separate buttons and Cancel.
3. Do you accept about 15 to 30 seconds (and no hard upper bound while an account's main cycle is slow) between the customer pressing "Stop and close" and the close?
4. Is `CSRF_ORIGIN_CHECK` on in production? If not, may the build switch it on with this feature?
5. Rate limit for the route: is 5 per minute per customer right?
6. Strategy guards: a customer's own loss should not count toward a strategy pause. Agree?
7. Should customers see and download `manual_stop` as that word in statements and exports, or as "Closed by you"?
8. Should "Stop and close" also apply to demo trades and to `pending` entries, as designed here?
9. Is a new audit table acceptable, or should customer stop events go into an existing admin table?
