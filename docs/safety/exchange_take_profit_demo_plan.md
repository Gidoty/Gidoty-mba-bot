# Bot-level demo plan: exchange-held take-profit (PR 147)

Status: plan and owner-run tooling only (updated by Card V after the owner's first bot-level run: the main loop did not process the demo account, see section 0a). Nothing here was run by Claude. No trade was placed, no key was read, no bot logic changed.
Tooling (owner-run, fake-exchange tests only): `ops/testnet/isolated_demo.py` (the isolated bot-level demo, tests in `tests/test_isolated_demo_helper.py`) and `ops/testnet/check_exchange_target_states.py` (the final-state check of section 9, tests in `tests/test_testnet_exchange_target_states_check.py`). Run the state check FIRST: if it fails, the bot-level demo would book the wrong reasons.

## 0. The recovery loop and demo trades (Card S)

Found while planning this demo, read from code at ec6bc66 and then reproduced on the fake exchange:

- `trader.reconcile_account` and `trader.check_targets_account` resolved credentials with `is_paper=False` and built the client with `sandbox=False`, whatever the trade's environment. The main path (`process_account`, trader.py:162 and :177) decides per trade.
- Account with ONLY a demo credential: the recovery loop skipped a demo trade (a deleted target was not re-placed).
- Account with BOTH a live and a demo credential: the recovery loop built a LIVE client with the live key and ran the demo trade against the LIVE exchange. On the fake exchange this booked the demo trade `externally_closed` (the live exchange showed no position) while its demo position stayed open, and a bot order on the live book for the same symbol was cancelled by the leftover sweep.

Card S (PR for `fix/recovery-paths-demo-environment`, base `feature/exchange-take-profit`) decides the environment per trade from `trades.is_demo` in both functions. Until Card S is merged AND deployed, the isolated demo in this plan must keep to a demo-only account (the helper's `guard` already requires exactly that: one customer, no live credential, no live flags), which is why the isolation rules in section 1 matter.

What can be measured, and when:

| Item | Before Card S is merged and deployed | After |
|---|---|---|
| Entry, stop, target placement | yes (main path, 30 s) | yes |
| Target and stop validation and repair | yes, by the main loop each round (30 s in the isolated setup, live default 300 s) | yes, also by the 15 s recovery loop |
| Target or stop fill booked once | yes, main loop | yes |
| The 15 s recovery check and its request cost | NOT measurable (the recovery loop does not handle demo trades) | measurable: `meter-summary` and `weigh` then include the 15 s check |
| Leftover sweep after a hand close | only through main-loop rounds | the 10 minute sweep in the recovery loop works |
| Restart with an open target trade (startup recovery) | main loop only | start-up `recover_once(include_healthy=True)` handles the demo trade |

Run the demo's 15 s measurements (section 5 items 1 and 2 for the recovery loop) only on a build that contains Card S. A run on an older build still answers every other row; mark the 15 s rows "not measured (build without Card S)" in the results table.

## 0a. The main loop did not process the demo account (Card V)

Found by the owner's first bot-level run from the integration branch (fffcad5): every main-loop round logged `account <id>: notification channel not linked yet, skipping until it is`. That line comes from `trader.process_account` (trader.py:96-98), which returns at once when `account.notification_target is None`. The earlier `setup` created the account with no target, so the main loop never ran a cycle for it: no `last_scanned_at`, no strategy scan, no `monitor_trade`. Everything that managed the demo trade came from the recovery loop (`scheduler.recover_once`, then `check_targets_account` and `reconcile_account`), which does not read the target. A healthy check logs nothing, so the log showed nothing either way. Section 8 used to call a missing target harmless because `lifecycle._notify` and `strategy_guards.alert_owner` skip it; it missed this early return.

What changed in the tooling (no bot module changed):
- `setup` now writes a clearly fake target, `isolated-demo-no-chat` (not a Telegram chat id). The main loop then processes the account.
- `run` replaces the scheduler's notifier (`scheduler.build_notifier`, scheduler.py:107) with one that writes `demo notifier: would send <n> characters` to the log and sends nothing. It also turns `TelegramNotifier.send` and `WhatsAppNotifier.send` into the same no-op, so a notifier built anywhere else (`strategy_guards.alert_owner`, `billing/notices.py`) cannot reach the network either. The env file refuses `OWNER_ALERT_CHAT_ID`, and the Telegram token must be the placeholder.
- `guard`, and every command that touches the app, refuses a state folder whose account has no target (an older `setup`) and one whose target is not the placeholder: delete the folder and run `setup` again.
- `status` prints the trading mode the account resolves to (DEMO expected; PAPER or LIVE is printed as a loud warning and `status` exits 1) and `last_scanned_at` with its age in seconds.

What this means for the results so far: any demo observation made before this change (the entry, the placement of the stop and target) came from `force-entry` (the helper calls the bot's open path itself) and the recovery loop. It is valid for what the recovery loop does, and says nothing about the main loop. Run the demo again from a fresh state folder.

Not verified: that the main loop's own cycle on a real demo account behaves as on the fake exchange (`status` shows `last_scanned_at` moving only on a run).

## 1. Isolation from the live service

The demo runs in its own folder, with its own database, lock file, environment file and process. The helper refuses to touch anything else.

| Item | Live service | Isolated demo | Read from |
|---|---|---|---|
| Working folder | live checkout and state | `~/mba-demo/state` (any folder you choose) holding `demo.env`, `demo.sqlite3`, `demo.lock`, `meter.jsonl`, `.mba-isolated-demo` | helper |
| Database | `DATABASE_URL` (default `sqlite:///./mba_bot.db`, config.py:653) | `sqlite:///<folder>/demo.sqlite3` | config.py:653 |
| Encryption key | `ENCRYPTION_KEY` (config.py:654) | a Fernet key the helper generates into `demo.env`. The live key is never read. | config.py:654 |
| Lock file | `MBA_BOT_LOCK_FILE` (default `./mba_bot.lock`, config.py:700), taken in main.py:34 | `<folder>/demo.lock`, so it cannot collide with the live lock | config.py:700, main.py:34 |
| Process and port | systemd service | a foreground process in your shell. The bot opens no listening port (no `listen`/`bind` in the bot process). The API server is not started. | grep, not proven by running |
| Interpreter | the service's | the bot's own virtual environment used read-only: `PYTHONDONTWRITEBYTECODE=1 /opt/mba-bot/.venv/bin/python <script>`, run from a clone that lives outside any `.env` tree. The VPS system `python3` is 3.10 and the bot needs 3.11 or newer, so no `python -m venv` and no `pip install` (nothing is installed or written into the service's folder). Both scripts put the clone's `src` first on the import path (isolated_demo.py:50-52 and check_exchange_target_states.py:41-44, read at fffcad5): `sys.path.insert(0, <clone>/src)` runs when that exact string is not yet on the path, which is the case for a clone that is not the venv's own checkout. | isolated_demo.py:50-52; check_exchange_target_states.py:41-44 |
| Telegram | live bot token | placeholder token `isolated-demo-no-telegram`, and the account carries the placeholder target `isolated-demo-no-chat` (section 0a). Nothing is sent: `run` replaces the notifier and every `send` with a log line. Without an owner chat `strategy_guards.alert_owner` only logs (strategy_guards.py:284-288), and the env file refuses an owner-alert variable. The token must be set because `notifications/__init__.py:13` raises when the channel is telegram and the token is unset. | scheduler.py:107, strategy_guards.py:284-288 |
| Exchange | live | demo only: the account is demo-enabled, the client is built with `sandbox=True`, and `exchange.assert_routing` proves demo-only hosts | onboarding.py:175, demo_runner.md |

### What makes a mistake impossible (each is a check in `isolation_problems`, run before every command that touches the app)

1. Marker file `.mba-isolated-demo` must exist in the folder. The helper writes it only in `setup`.
2. `demo.env` must be mode 0600 and contain only these names: `DATABASE_URL`, `ENCRYPTION_KEY`, `MBA_BOT_LOCK_FILE`, `DEMO_RUNNER`, `EXCHANGE_TAKE_PROFIT`, `TAKE_PROFIT_MODE`, `POLL_INTERVAL_SECONDS`, `RECOVERY_INTERVAL_SECONDS`, `ENABLED_STRATEGIES`, `TELEGRAM_BOT_TOKEN`. Any other name (a payment, mail, JWT, owner-alert or Binance variable) refuses.
3. `DATABASE_URL` and `MBA_BOT_LOCK_FILE` must point inside the folder. A live path refuses.
4. `DEMO_RUNNER=true`, `TAKE_PROFIT_MODE=off`, `EXCHANGE_TAKE_PROFIT` true or false, Telegram token equal to the placeholder.
5. The database (opened read-only with the stdlib) must carry `PRAGMA user_version = 7742001`, hold exactly one customer with an `.invalid` address, zero live credentials, at most one account, and no `live_trading_enabled_at` or `bot_started_at`. A live database has none of this, so pointing the helper at it refuses.
6. No `.env` file in any folder above the code (python-dotenv searches upward, config.py:20). `PYTHON_DOTENV_DISABLED=1` is also set as a second guard.
7. The app is started with an environment built only from `demo.env` plus `PATH`, `HOME`, `LANG`, `LC_ALL`, `PYTHONPATH`. Variables exported in your shell (for example the live service's) are dropped.
8. Refuses when started under systemd (`INVOCATION_ID` or `JOURNAL_STREAM` set).
9. The account's `notification_target` must be the placeholder `isolated-demo-no-chat`. `None` (an older `setup`, whose account the main loop skips) and any real-looking chat id both refuse, with the message to delete the folder and run `setup` again.
10. `force-entry` refuses a non-demo account, a live-flagged account, spot, `EXCHANGE_TAKE_PROFIT` off, an open trade in the database, an existing position, or resting bot orders.

Not verified: that `PYTHON_DOTENV_DISABLED` is honored by the python-dotenv version on your machine (it is by 1.2.3 here). Guard 6 does not depend on it. Not verified: that no live database ever carries user_version 7742001 (it is a number chosen for this tool; SQLite leaves it at 0 by default and Alembic does not use it).

## 2. Creating the demo account and entering keys

You type the keys. Claude never sees them. Keys are never arguments, never printed, never logged and never written in clear.

1. Create the demo API key on Binance Futures demo. Give it trade rights, no withdrawal. Restrict it to your IP if the page offers it.
2. `python ops/testnet/isolated_demo.py setup --dir ~/mba-demo/state --pair BNB/USDT --capital 100`
3. The helper asks for the API key and secret at a hidden prompt (`getpass`). It then:
   - generates a Fernet key for this folder and writes `demo.env` (0600);
   - checks the keys with `fetch_balance` on a sandbox client (nothing stored if refused, balance not printed);
   - creates one customer (`isolated-demo@example.invalid`, paid), one futures account with `demo_enabled_at` set and the placeholder notification target, and a `DemoCredential` row encrypted with the folder's own key;
   - sets `user_version`.
4. The live `ENCRYPTION_KEY` is never read. The demo credential is unreadable by the live service and the live key cannot decrypt it.

Not tested: the interactive prompt of `setup` itself (the tests drive its parts, not a terminal). Test it first with a wrong key and expect "nothing was stored".

## 3. Settings and the entry

`demo.env` as written by `setup`:

```
DEMO_RUNNER=true
EXCHANGE_TAKE_PROFIT=true
TAKE_PROFIT_MODE=off
POLL_INTERVAL_SECONDS=30
RECOVERY_INTERVAL_SECONDS=15
ENABLED_STRATEGIES=ema
```

- `EXCHANGE_TAKE_PROFIT=true` and `TAKE_PROFIT_MODE=off` are the only allowed combination (the refusal table in exchange_take_profit.md).
- `ENABLED_STRATEGIES=ema` keeps the normal strategy path possible. The EMA strategy on the 1h timeframe signals rarely, so do not wait for it.
- The poll interval is 30 s (live default 300 s, config.py:655) so steps finish in minutes. The recovery interval is the live default 15 s (config.py:698).

### Forced entry (`force-entry`)

It calls the bot's own `lifecycle.open_live_trade`: write-ahead row, entry market order, fill read, stop placement and confirmation, then the target. It uses the minimum quantity and a stop at `price x (1 - r/100)` for a long (`--r-pct`, default 0.2 percent). 1R is therefore about 0.2 percent of price and the target about 0.2 percent above entry, so a fill needs only a small move and may take minutes or hours. Use a larger `--r-pct` (0.5) for the steps where you want it to NOT fire while you test.

`force-entry` runs in its own process, so it appends the bot's own INFO lines of the open path to `~/mba-demo/state/demo.log` while it runs (the file handler is attached for the call and removed after). The log keeps the `run` format. Nothing from the exchange client's own logger is written.

### Watching the price (`watch`)

`mba_py ops/testnet/isolated_demo.py watch --dir ~/mba-demo/state --max-minutes 30 --interval 30` prints one line every interval: UTC time, last price, mark price, mark minus last in price and in percent of price and, for an open trade, its id, side and how far the last price is from the stop and from the target in R units (R is the distance from entry to the initial stop; a positive number is distance still to go). It ends when no trade is open, with a final line (close_reason, exit, r_multiple) for the trade it watched, or after `--max-minutes`. It reads public prices and the demo database only, places no order and refuses a folder that is not the isolated one. Use it for steps 4.3 and 4.4; it does not make a fire more likely.

What it bypasses:
- the strategy signal and the closed-candle checks;
- risk sizing against allocated capital (it uses the minimum size);
- the leverage and margin-mode reads and ceilings;
- the pre-entry protection check, strategy guards, the multi-trade risk cap.

What it does not bypass: the kill switch, the one-trade rule, the signal gate after a take-profit close (so step 4.7 tests the real gate), the stop confirmation, and everything from the entry order onward. No bot code knows about this script. Because it skips the entry-side reads, it proves nothing about those reads.

### An entry the bot opens by itself (EMA signal)

With the main loop processing the account (section 0a) and `ENABLED_STRATEGIES=ema`, a real EMA signal can open a demo trade without `force-entry`. It is a real order on the DEMO system, sized by the bot's own risk rules against `--capital`, with a stop and, because `EXCHANGE_TAKE_PROFIT=true`, a target. The main loop can also close it: an opposite EMA crossover is an exit (`lifecycle.monitor_trade` with `crossover_exit`, trader.py), and so is the stop or the target. This is the one thing in the demo that places an order without you typing a command. What you do:
1. Notice it: `status` shows a trade you did not enter, or the log shows the entry lines.
2. Record it as a result of its own: `status` output (percent and R only), the log lines from the entry, which strategy id it carries. Mark checklist rows 4.1 and 4.2 from it as "strategy entry" next to the force-entry result; a strategy entry also runs the entry-side reads that `force-entry` skips.
3. Then choose: leave it running until the stop, the target or an exit closes it (the other steps that need a flat symbol, `force-entry` and `fill-slots`, refuse while it is open), or end it: Ctrl+C the bot, run `cleanup` (type yes), confirm flat.
4. Do not hand-close it as a test. That is row 4.5 and needs its own note.
Not verified: that a strategy entry on the demo system is accepted at the minimum size that the risk rules compute for `--capital 100`. If the bot refuses it for size, the log says so and nothing is placed.

## 4. Checklist: what the demo must observe

Run the bot with `run` and read its log (`demo.log`) plus `status` (mode, last scan, trade rows as percent and R only, resting orders).

The "Loop that does it" column is read from code at fffcad5 (the integration branch). The main loop is `scheduler.run_poll_forever` (every `POLL_INTERVAL_SECONDS`, 30 s here): `process_account` (trader.py) calls `_manage_live_trade` for an open live or demo trade, then `lifecycle.reconcile_trade`, which validates and repairs the target every round (lifecycle.py:1461-1465). The recovery loop is `scheduler.run_recovery_forever` (every 15 s): `check_targets_account` runs `exchange_target.light_check` for a healthy trade (trader.py:2591) and hands anything off-plan to the same `reconcile_trade`; the 10 minute leftover sweep `sweep_leftovers` (trader.py:2601) runs only there. The start-up pass `recover_once(include_healthy=True)` (scheduler.py:402-410) runs once before both loops. "Both" means either loop reaches the same shared function, so the result does not depend on which loop saw it first. "Neither" means the helper's own call does the action (`force-entry`, `fill-slots`, `break`, `cleanup`) and the loops only read it back. The build contains Card S, so the recovery loop handles demo trades (section 0).

| # | Observe | Loop that does it | Evidence |
|---|---|---|---|
| 4.0 | The main loop processes the account | main loop | `status` prints `MODE: DEMO` and `MAIN LOOP: last scanned <n> s ago` with n below 3 poll intervals (90 s), and `last_scanned_at` moves between two `status` calls. The log never shows `notification channel not linked yet`. Log lines `demo notifier: would send <n> characters` appear when the bot would have sent a message. |
| 4.1 | Entry fill and stop confirmed before the target | neither: `force-entry` runs the bot's open path itself. A strategy entry would need the main loop. | Log: the order of the lines is visible only for a trade the bot opens from its own signal path (the main loop's log) or, for a `force-entry` trade, in `demo.log`: `force-entry` runs in its own process and appends the bot's own INFO lines to the state folder's `demo.log` for the length of the call (isolated_demo.py `demo_log_handler`). The open path logs the target (`exchange take-profit placed at ...`) and the entry fill. It logs nothing about the STOP placement, unless Card W (A3) is merged, which adds `protective stop placed at ...`. With the target line only, the order is read from the DB and the exchange. DB: `protection_status=protected` while `target_state` is `planned` then `active`. Exchange: `status` lists one resting stop (id ends `s`) before a target (id ends `g1`).  |
| 4.2 | Target placed and read back | placed by `force-entry` (neither); read back and validated every round by both | Log: `exchange take-profit placed at <price> (CONTRACT_PRICE)`. DB: `target_price` = entry + R rounded to tick (long), `target_seq=1`, `target_state=active`, `target_fails=0`. Exchange: the target is `TAKE_PROFIT_MARKET`, closePosition, CONTRACT_PRICE.  |
| 4.3 | Target fills: books once, cancels the stop | both (either loop books it, never twice) | DB: one closed trade row, `close_reason=take_profit_market`, `exit_price` near target, r_multiple about 1.0 less costs. Exchange: no resting orders on the symbol, position 0. Log: no second close line. Use `force-entry --r-pct 0.3` or larger so the stop and the target leave the price some room, then `watch` (below the table) to see how far the last price is from each in R. No distance guarantees a fire: the market may never get there. If it does not within the time you set, record "not observed" and do not move the market by hand (see 4.5 for a hand close, which is a different test).  |
| 4.4 | Stop fills: books once, cancels the target | both (either loop books it, never twice) | Use `force-entry --r-pct 0.3` or larger and `watch`; the price has to fall to the stop. No distance guarantees a fire, so record "not observed" if it does not. DB: `close_reason=exchange_stop_triggered` (the stop's label), one row. Exchange: no resting orders. Telegram label (never sent here): "stop-loss triggered at Binance".  |
| 4.5 | Hand close (the booking) | both for the booking, the start-up pass included | Close the position by hand in the demo web UI. Observed exchange behaviour: when a position was closed by hand while the bot was stopped, the stop and target closePosition orders were no longer resting about 20 seconds later. Binance expires closePosition conditional orders itself when the position goes to zero. A hand close therefore cannot provoke the bot's leftover sweep on the demo. The sweep log lines `leftover_cancelled` and `cancelling a bot conditional order` are written only when the sweep finds an order still resting, so do NOT expect them. Pass: the trade is booked exactly once with `close_reason=externally_closed`, the exit price is the average of the closing fills, the position is 0 and nothing is resting (`status`). When the bot was stopped during the hand close, the booking happens within the first minute after start-up. The leftover sweep itself is covered by offline tests only; record it as "not observable on the demo". Stop rule: if an order still rests after 10 minutes, record it and run `cleanup`.  |
| 4.6 | Stop and target firing in one round | not observable | Cannot be forced on demo. Covered offline with the fake exchange (tests in PR 147). Record "not observed". If both ever fire, expect one row, label of the stop.  |
| 4.7 | New entry blocked in the same candle after a take-profit close, allowed in a later candle | the gate runs in `force-entry`'s open path (neither); the close before it is booked by both | After 4.3, run `force-entry` again inside the same 1h candle. Expect refusal and the log line `not entering <pair>: the last trade on this pair and strategy was closed by its take-profit and no new candle has opened (a fresh signal is required)`, no order sent. Run `force-entry` again after the next hour opens: allowed. Timing: enter near :50, expect the block until :00 of the next hour (the bucket is the strategy timeframe, default 1h). Note `force-entry` has no strategy id of its own, so confirm in the first run which strategy id the trade carries and that the gate used the same one.  |
| 4.8 | Placement failure path | first try inside `force-entry` (neither); tries 2 and 3 by both | Run `fill-slots --leave 1` while flat. It places non-bot conditional orders (prefix `chkfill`, minimum size, trigger 35 percent below price) until Binance refuses, then frees one slot. Then `force-entry`: the stop takes the free slot, the target is refused. Expect the log `exchange take-profit placement failed (<reason>), try 1 of 3`, tries 2 and 3 on later rounds, then `target_state=take_profit_unavailable`, `target_fails=3`, trade still open with its stop, nothing force-closed. The demo limit is unknown (27 conditional orders were accepted without refusal in the earlier run). If `fill-slots` reaches its cap of 150 without a refusal, this path cannot be provoked on demo, so record "not provokable". It cancels every filler it placed. `cleanup` also cancels `chkfill` orders.  |
| 4.9 | Setting switched off while a target trade is open | both (stored rows govern) | Open a trade with the target on. Stop the bot (Ctrl-C), set `EXCHANGE_TAKE_PROFIT=false` in `demo.env`, run `guard`, start `run`. Expect the target to still be validated every round (stored rows govern): delete the target with `break --role target` and see it re-placed. Deleting an order does NOT log `does not match the plan`: that line is for an order that rests with wrong fields. A deleted target is re-placed and logs `exchange take-profit placed at <price> (CONTRACT_PRICE)`, with a new target id in `status`. Restore `EXCHANGE_TAKE_PROFIT=true` afterwards. The second half (a NEW trade with the setting off gets no target) cannot be run with `force-entry`, which refuses with the setting off: not testable with the helper; offline tests only.  |
| 4.10 | Restart while a target trade is open | recovery loop only for the start-up pass (`recover_once(include_healthy=True)`); both afterwards | Ctrl-C the process, start `run` again. Expect the trade to be loaded as is, no second target, `target_seq` unchanged unless repaired, `status` shows one stop and one target. Delete the target after restart with `break --role target` and expect a repair (a new id with a higher sequence). On a build without Card S, start-up recovery skips the demo trade (section 0), so repair comes from the main loop; with Card S it comes from the start-up recovery too.  |
| 4.11 | Stop repaired too | both (`reconcile_trade` repairs) | `break --role stop`. Expect a new stop with a new id in `status`. Deleting an order does NOT log `does not match the trade`: that line is for a resting order with wrong fields. A code read finds no INFO line for a re-placed stop on this build, so the evidence is the stop's id change in `status`. With Card W (A3) merged, `protective stop placed at <price> (client id ...<tail>)` is logged. The position must not stay without a stop longer than one main-loop round plus the repair call.  |

Stop rule for every step: if the position has no stop on the exchange and the bot does not repair it within 3 main-loop rounds (90 s), stop the bot, run `cleanup`, and report the log. A missing stop is the one result that ends the demo.

Stop rule for `break`: `break_order` waits up to 600 seconds for a repair (isolated_demo.py, `break_order`, `timeout=600`). If a `break` command has not returned after 90 seconds: (1) press Ctrl+C in that window first; (2) run `status` and look at the resting orders; (3) if no stop rests on the exchange, stop the bot (Ctrl+C in the bot's window) and run `cleanup`. If a stop rests and only the target is missing, note it as a failed repair, leave the bot running for one more minute, run `status` again, and then stop and run `cleanup` if it is still missing. Never wait out the 600 seconds with a position open.

## 5. Measurements

| # | Measurement | Loop that does it | How to read it |
|---|---|---|---|
| 5.1 | `weigh` (bot stopped, one open trade with a target): the used-weight change per call of the open-orders call and of the position read. The requests and weight per minute of the 15 s check must NOT be computed from these two calls: take them from the per-path counts in `meter-summary` (5.2). A healthy pass was FOUR requests (exchangeInfo, leverageBracket, positionRisk, openAlgoOrders), because every pass builds a new client; after Card W (a pass inside the account-mode cache window) it is TWO (openAlgoOrders and positionRisk), plus one exchangeInfo and one leverageBracket when the carried market data expires (every 10 minutes) and the account-mode reads every 2 minutes. | neither (the helper makes the calls itself, with the bot stopped so nothing else moves the counter). It measures the two reads the recovery loop's `light_check` makes (trader.py `_check_targets_environment`, exchange_target.py:289). The main loop adds its own open-orders call per round (lifecycle.py:1461-1465), so the per-call weights apply to both. | Earlier owner run: open-orders weight 1 per call, median 347 ms. The position read has not been measured. |
| 5.2 | `meter-summary` after a run: request counts per path per minute, failures, the median latency and the highest `x-mbx-used-weight-1m` seen in any minute. The meter records the URL path only, never query strings or signatures. | both, summed. The meter wraps every client the process builds, so it cannot tell the loops apart. `meter-summary` also prints `failures_by_path_and_code`: per path the exception class name and the Binance error code of each failed request (never any message text). Expected from the code, per minute with a healthy trade: the recovery loop makes 4 passes per minute; each pass is 4 requests before Card W and 2 after it (open orders, position), so the per-path counts show 16 per minute before and 8 after, plus the occasional exchangeInfo, leverageBracket and account-mode reads. The main loop makes 2 rounds and reads the position, the stop state, the open conditional orders and the candles (counts per round are not derived here). | Do not split the totals by loop. The requests and weight per minute come from these per-path counts, multiplied by each path's weight, not from two calls. |
| 5.3 | `break --role target` or `--role stop`: seconds from the cancel to a new resting order with a new client id. It cancels exactly one order and reads back every second until the replacement shows. | both: whichever loop's round comes first repairs it. Expect at most about 15 s (recovery) and never above about 30 s (main) plus the repair call. A result above 45 s needs an explanation before anything else. | `break` waits up to 600 s. The stop rule in section 4 says what to do when it has not returned after 90 s. |
| 5.4 | Limits to read the result against: a Binance request weight cap of 2400 per minute is published for the main API | not a loop | Binance documentation, not read in this session, verify before relying on it. |

Run the 15 s measurements (5.1, and the 15 s part of 5.2) only on a build that contains Card S (section 0); the integration branch does.

## 6. Run sheet

Which build to run (all steps below): the integration branch `demo/exchange-take-profit-integration` (main plus PR 147, PR 149 and PR 148, merged in that order). Do NOT run the isolated bot-level demo from PR 147 or PR 148 alone: PR 147 without PR 149 treats every healthy resting target as wrong and replaces it every round (section 9), and without PR 149 the recovery loop does not handle demo trades (section 0). Note `git rev-parse --short HEAD` in your results.

How to run the scripts (read-only use of the bot's own interpreter)
- The VPS system `python3` is 3.10 and the bot needs 3.11 or newer. Do NOT run `python -m venv` or `pip install`. Use the bot's own virtual environment, read-only, from a separate clone:
  `git clone <repo-url> ~/mba-demo/code && cd ~/mba-demo/code && git checkout demo/exchange-take-profit-integration`
  The clone must live outside the live checkout and outside any folder tree that holds a `.env` (guard 6 refuses otherwise).
- Define once per shell: `mba_py() { env -u PYTHONPATH PYTHONDONTWRITEBYTECODE=1 /opt/mba-bot/.venv/bin/python "$@"; }`. `-u PYTHONPATH` keeps a shell variable from putting other code first; `PYTHONDONTWRITEBYTECODE=1` stops the interpreter writing `.pyc` files. Check `mba_py --version` prints 3.11 or newer.
- Why the clone's code is the code that runs (read from code, not run on the VPS): both scripts compute the clone's root from their own file path and run `sys.path.insert(0, <clone>/src)` when that string is not already on the path (isolated_demo.py:50-52, check_exchange_target_states.py:41-44), so `import mba_bot` finds the clone's `src` before any install in the venv. `guard` prints the file the import would come from and refuses when it is not under the clone's `src`.

Step 0 (before anything else): the final-state check, section 9
0a. `export DEMO_API_KEY=...` and `export DEMO_API_SECRET=...` typed in your own shell (hidden entry, for example `read -s DEMO_API_KEY; export DEMO_API_KEY`). Never put them in a file or on the command line.
0b. `mba_py ops/testnet/check_exchange_target_states.py --symbol BNB/USDT --out target_states.txt`. Type yes. Options (defaults unchanged): `--near 0.0004` is how far the firing order rests from the price, as a fraction (0.0004 is 0.04 percent), allowed 0.0002 to 0.005. A SMALLER `--near` fires sooner: the script re-places the near trigger around a fresh price every 20 seconds (`recenter_every`), so the price only has to move that far inside those 20 seconds, and a smaller distance is easier to reach. A larger `--near` fires later and costs more slippage. `--wait 180` is the seconds each case waits for a trigger, allowed 30 to 900. `--case target|stop|both` (default both) runs one case alone; `--case stop` runs case 2 without case 1. Values outside the range are refused before any request. If a case ends INCONCLUSIVE with "neither trigger was reached" on a quiet market: first `--wait 600`, then `--near 0.0002 --wait 600`. If it ends INCONCLUSIVE with "refused as already met 3 times": read the printed `last` and `mark` prices of each try, then use a larger `--near`. The values used are printed in the results table (row "options"). The check never places a trigger closer than 2 ticks to its reference price, so Binance should not refuse one as already met (-2021, -4142), and it prints the last price and the mark price on every try. It needs the symbol flat with no open orders and refuses otherwise. Stop rule: any UNEXPECTED, INCONCLUSIVE or FAIL line ends the run; paste the table back. Do not start the bot-level demo until the table is read.
0c. `unset DEMO_API_KEY DEMO_API_SECRET`.
0d. Run step 0 ONCE MORE from the integration branch after the first run. A PASS on the rows "target_mismatches on the healthy resting order" and "stop_mismatches on the healthy resting order" is the real-data check of the Card S fix. Paste both tables.

Setup (once; a state folder made by an older `setup` is refused: `rm -rf ~/mba-demo/state` and run setup again)
1. `mba_py --version` prints 3.11 or newer. Stop if not.
2. `mba_py ops/testnet/isolated_demo.py setup --dir ~/mba-demo/state --pair BNB/USDT --capital 100`. Stop if it refuses the keys.
3. `mba_py ops/testnet/isolated_demo.py guard --dir ~/mba-demo/state`. Stop unless it prints PASS.

Each session
4. Confirm the live service is untouched (you do this in your own shell; nothing here touches it).
5. Start the bot inside tmux so a closed SSH window does not stop it: `tmux new-session -d -s demo "cd ~/mba-demo/code && env -u PYTHONPATH PYTHONDONTWRITEBYTECODE=1 /opt/mba-bot/.venv/bin/python ops/testnet/isolated_demo.py run --dir ~/mba-demo/state 2>&1 | tee ~/mba-demo/state/demo.log"` (a tmux shell does not have the `mba_py` function, so the full interpreter path is written out). Look at it with `tmux attach -t demo` (detach with Ctrl-b d). Stop it with `tmux send-keys -t demo C-c`. This is "terminal A" below.
6. In terminal B: `status`. It must print `MODE: DEMO` and `MAIN LOOP: last scanned <n> s ago ... it is processing this account`. If it prints `!!! MODE: PAPER` or `LIVE`, or says the account was never processed, stop the bot and report. Then `force-entry --side long --r-pct 0.5`, then `status`. Stop if no stop rests after one main-loop round. `status` flags the MAIN LOOP line when the last scan is older than 90 seconds (3 poll intervals). After a round that was skipped because the recovery check held the account, the gap between scans can reach about 64 seconds: that is normal and is not flagged. (Every command in terminal B is `mba_py ops/testnet/isolated_demo.py <command> --dir ~/mba-demo/state`.)
7. Work through the checklist 4.0 to 4.11 in order. Mark each PASS, FAIL or not observed. If the bot opens a trade by itself from an EMA signal, follow section 3 ("An entry the bot opens by itself").
8. After step 4.8: `cleanup` and confirm no `chkfill` orders remain.
9. Measurements: stop the bot, `weigh`, then `meter-summary`.

Cleanup (always, also after any stop)
10. Stop the bot: `tmux send-keys -t demo C-c` (or Ctrl-C in its window). `mba_py ops/testnet/isolated_demo.py cleanup --dir ~/mba-demo/state` and type yes. It cancels bot-prefixed and `chkfill` orders and market-closes the position (reduce only). It must report 0 bot orders and 0 position left.
11. Confirm in the demo web UI: flat, no open orders.
12. `status` shows no open trade. To start over, delete the folder.

Results table to paste back whole

| Step | Result (PASS / FAIL / not observed) | Evidence (log line, DB field, exchange state) |
|---|---|---|
| 0 state check, case 1 (target fires): which filled; target and stop state (bot and raw); bot reason | | |
| 0 state check, case 2 (stop fires): same fields, and the last and mark price of each try | | |
| 0 state check, resting orders raw (closePosition, reduceOnly, workingType, priceProtect, timeInForce) and the two mismatch rows | | |
| 4.0 main loop processes the account (`status` mode and scan age) | | |
| 4.1 stop before target | | |
| 4.2 target placed, read back | | |
| 4.3 target fill books once | | |
| 4.4 stop fill books once | | |
| 4.5 hand close and sweep | | |
| 4.6 stop and target same round | | |
| 4.7 same-candle block, later candle allowed | | |
| 4.8 placement failure | | |
| 4.9 setting off with open target trade | | |
| 4.10 restart with open target trade | | |
| 4.11 stop repair | | |
| weigh: weight per call (open orders, position) | | |
| meter-summary: requests/min, failures, max used weight | | |
| break target: seconds to repair | | |
| break stop: seconds to repair | | |
| cleanup: flat, no orders | | |

## 7. What a demo cannot prove

- `CONTRACT_PRICE` on a spike. The target triggers on the last traded price, so a one-tick wick can fire it where the mark-price stop would not. Demo liquidity is thin and not the live book, so a demo wick says little about live behaviour.
- Live-exchange differences: order limits per symbol, rate limits, matching under load, fill slippage on a full close, partial fills, fees (the demo fee schedule may differ).
- Both orders firing in the same round on the exchange (section 4.6). Only the fake exchange covers it.
- The sweep timing in the recovery loop, and the 15 s request cost, until Card S.
- That the helper's `force-entry` matches a real strategy entry. It skips the entry-side reads.

Watch in the first live trades (after your written approval, with the setting on and the polled layer off):
- Target placed within one round after the stop confirmation; `target_state=active`.
- On a take-profit close: one row, `take_profit_market`, exit near the target, no resting orders afterwards.
- Count of `take_profit_unavailable` and `exchange take-profit placement failed` lines.
- Any `leftover_cancelled` or `leftover_not_cancelled`.
- The cost of a full close at 1R against the previous behaviour, which you already accepted.
- A target fired by a wick that the mark-price stop did not confirm.

## 8. Assumptions

Read from code (file and line at ec6bc66):
- config.py:20 `load_dotenv()` at import, searches upward, does not override existing variables.
- config.py:653 DATABASE_URL default, :654 ENCRYPTION_KEY, :655 POLL_INTERVAL_SECONDS default 300, :698 RECOVERY_INTERVAL_SECONDS default 15, :700 MBA_BOT_LOCK_FILE default, :742 DEMO_RUNNER, :763 EXCHANGE_TAKE_PROFIT.
- main.py:34 lock, :37 `init_db`.
- onboarding.py:175 demo mode resolves when paid, demo-enabled and no live flags.
- notifications/__init__.py:13 raises when the Telegram token is missing.
- lifecycle.py:207-211 `_notify` skips when there is no notification target. This is true but was NOT the whole story: trader.py:96-98 returns from `process_account` at once when the target is None (section 0a).
- strategy_guards.py:284-288 `alert_owner` only logs without a token and an owner chat.
- Card V, read at fffcad5: trader.py:96-98 (early return without a target), :105 (`last_scanned_at` set), :114-122 (mode resolution with `demo.available`), :2554-2601 (`check_targets_account`, `light_check`, `sweep_leftovers`); lifecycle.py:1461-1465 (`exchange_target.check` every round inside `reconcile_trade`); scheduler.py:107 (the one `build_notifier` call), :311-328 (recovery loop), :375-385 (poll loop), :402-414 (start-up recovery, then both loops); notifications/telegram.py:41 and :49 (the only code that posts to api.telegram.org); billing/entitlement.py:98-100 (`is_entitled` returns `has_paid` while `SUBSCRIPTION_BILLING_ENABLED` is off); demo.py:32-40 (`demo.available`); isolated_demo.py:50-52 and check_exchange_target_states.py:41-44 (clone's `src` first on the import path).
- trader.py:162 and :177 main path handles demo; trader.py:2503-2508 and :2544-2547 recovery paths do not.
- account.py (about :760 to :860) demo-credential routes check keys with `fetch_balance` on a sandbox client.
- exchange_target.py log lines as quoted in section 4.
- Section 9: exchange_target.py `reason_when_flat`; lifecycle.py:1436-1440 (stop rule); venue.py:997-1015 (`closed` becomes `triggered`, other statuses pass through) and :1033-1049 (`get_protection`); `signal_already_used` keys on the two take-profit reasons.

Not verified:
- Card V: that `/opt/mba-bot/.venv` has the dependencies the clone needs (the clone's own `src` runs on that interpreter; `guard` prints where `mba_bot` is imported from), and that the venv is Python 3.11 or newer (the run sheet checks `mba_py --version`).
- Card V: that the main loop's cycle on a real demo account behaves as on the fake exchange; the fake-exchange test shows `process_account` reaching `_manage_live_trade`, nothing more.
- Card V: that no other path in the bot process can reach the network outside the exchange client. The no-send test covers httpx, urllib and raw sockets during one demo cycle, and the replaced `send` methods cover Telegram and WhatsApp. The billing and mail paths are not started by the bot process (they are API-server code paths), which is read from the call sites, not proven by running.
- That the python-dotenv version on your machine honors `PYTHON_DOTENV_DISABLED`.
- That no live database carries `user_version` 7742001.
- The demo conditional-order limit (27 accepted, no refusal), and whether demo accepts every call the live API does.
- That the billing and other background loops are no-ops in the isolated database.
- The bot process opens no listening port: found by search, not by running.
- The interactive `setup` prompt (only its parts are tested).
- What Binance returns for a fired algo order (section 9): unknown until the state check is run.
- The Binance weight cap quoted in section 5, and every Binance behaviour in this plan, until read from the official page or proven on demo.

## 9. Open risk: the reason for a close depends on the state Binance reports for the fired order

What the code does (read at ec6bc66):
- `exchange_target.reason_when_flat` (exchange_target.py, in "closes") returns `take_profit_market` only when `venue.get_protection(KIND_FUTURES_TARGET, target id)` returns a state of `filled` or `triggered`, the stop did not fire, and the trade owns a target. Any other answer, an exception, or "not found" returns None.
- `lifecycle.reconcile_trade` (lifecycle.py:1436-1440) books `exchange_stop_triggered` only when the stop's state is `filled` or `triggered`, otherwise `externally_closed`. Then `reason_when_flat` may relabel it as the target.
- `FuturesVenue._protection_from` (venue.py:997-1015) maps the ccxt status `closed` to `triggered` and passes every other status through unchanged (`canceled`, `expired`, `open`, ...).
- `FuturesVenue.get_protection` (venue.py:1033-1049) asks `fetch_order` with `trigger=True` and `clientAlgoId`. `OrderNotFound` or `BadRequest` leads to a scan of the open conditional orders, then to None. Its own comment says Binance answers unknown OR completed algo ids with a generic error.
- The fresh-signal rule keys on `take_profit_market` and `take_profit_immediate` only (exchange_target.py, `signal_already_used`), so a take-profit close booked `externally_closed` does not block a same-candle re-entry, and the owner's records carry the wrong reason.

What the owner's two runs of `check_exchange_take_profit.py` showed: Binance removed the other closePosition order itself, and the script printed "one of them (or both) filled" without saying which and without reading either order's final state. Nothing in the repository shows what the algo-order query returns after a conditional order fires. Not verified.

The check: `ops/testnet/check_exchange_target_states.py` (step 0 of the run sheet). Two cases with one minimum position each: the target fires, then the stop fires. It places both orders through the bot's own venue methods (`place_protection`, `place_take_profit`) with the bot's own client-id format. After the position is flat it prints, per case:
1. which order filled and how that was decided: the closing fill from the account's trade history (`venue.realized_exit`), compared with the two trigger prices (the nearer trigger wins; "unknown" when no fill is found or both are equally near);
2. both orders as the bot reads them (`venue.get_protection`: state, filled, average, or "not found");
3. both orders raw (`fetch_order` on the algo route): the `status` field and the raw `info`;
4. what the bot's reason logic returns (`reason_when_flat` for the target; the stop rule of lifecycle.py:1439-1440) against what the evidence says it should be, as PASS or FAIL.

How to read the result:
- Both cases PASS: Binance reports the fired order as filled or triggered; the current logic labels both closes correctly on demo.
- A FAIL names the state the fired order reads (canceled, expired, finished, not found). Then the current logic books `externally_closed` for a close the bot itself placed, on demo at least.

### Result so far (owner's third run of the check, BNB/USDT demo, commit 5b0c011)

- Case 1 (the target fires): PASSED. The closing fill was a market order at 0.007 percent below the target trigger, far from the stop trigger. The target read through `venue.get_protection` as `state=triggered` (raw: status `closed`, algoStatus `FINISHED`, actualType `MARKET`, orderType `TAKE_PROFIT_MARKET`, closePosition true). The stop read `state=expired` (raw: status `expired`, algoStatus `EXPIRED`, orderType `STOP_MARKET`, closePosition true, timeInForce `GTE_GTC`): Binance expires the other order itself. The bot's reason logic returned `take_profit_market`, which matched the evidence.
- Case 2 (the stop fires): NOT yet tested. The third run stopped before it: Binance refused the near stop with code -2021 ("Order would immediately trigger") and the script ended with an unexpected error. The script now reads a fresh price right before each trigger and retries (section 9, "What the check prints now").
- Case 2, the fifth run (owner, BNB/USDT demo): INCONCLUSIVE after three -2021 refusals in a row. The last price read was 565.9 on every try and the near stop sat 0.03 percent below it, so the last price did NOT move between the reads and the orders. The earlier wording ("the market moved through the trigger between the price read and the order") was therefore wrong for that run and is removed. Hypothesis, NOT verified: the stop's workingType is MARK_PRICE, so Binance may compare the trigger with the mark price, which can be below the last price. The check now prints the mark price next to the last price on every try and places the near STOP below the lower of the two for a long (the target keeps the last price, as its workingType is CONTRACT_PRICE). The next run settles it.
- Card T (reason from fills) is NOT needed for the target case on this evidence. It stays a proposal for the stop case, pending the result of case 2.
- Finding 1, CONFIRMED ON DEMO FOR RESTING ORDERS (owner's fourth run, commit 471ee18, BNB/USDT demo, `--near 0.0008 --wait 300`): resting STOP_MARKET and TAKE_PROFIT_MARKET orders from `fetch_open_orders` both report `closePosition=true` AND `reduceOnly=true`, although the bot sent no reduceOnly. workingType was MARK_PRICE for the stop and CONTRACT_PRICE for the target; priceProtect false; timeInForce GTE_GTC; quantity 0.0; algoStatus NEW. On the build WITHOUT the Card S fix, `target_mismatches` returned `['reduce_only']` for the healthy resting target (FAIL) and `stop_mismatches` returned none (PASS). So the old comparison would have cancelled, re-numbered and re-placed every healthy target every round. The Card S fix (PR 149) is needed on real Binance data, and PR 147 must not ship without PR 149. Case 1 of that run ended INCONCLUSIVE (no trigger reached in 300 s) and case 2 was not reached, so the final-state results above (case 1 on the third run) are the only final-state evidence so far.
- Still NOT verified after the fourth run: case 2 (stop fires) final states; that the fix makes `target_mismatches` PASS on real data (rerun the check from the integration branch, section 6 step 0); a healthy target staying put over many rounds on demo.

### What the check prints now

Right after both orders are placed (before the position closes), per case: the raw resting orders from `fetch_open_orders` (trigger=True) with orderType, side, closePosition, reduceOnly, workingType, priceProtect, timeInForce and the trigger visible and the whole raw `info` uncut; what `venue.list_open_conditional_bot_orders` returns for them; and what `target_mismatches` and `stop_mismatches` return for each healthy resting order (PASS when empty, FAIL with the list otherwise). A FAIL on a healthy order ends the run as not clean. On a build without the Card S fix, a resting target that Binance reports with reduceOnly=true shows as a FAIL here: that is the evidence the fix is needed.
Each trigger is placed on the correct side of a price read immediately before its order. On every try the check also reads the mark price (ccxt `fetch_mark_price`: a read-only public call that the bot itself never makes; if it cannot be read the check says so and uses the last price) and prints both. The stop is placed relative to the lower of mark and last (a long position), the target relative to the last price. A refusal as already met (-2021, -4142) re-reads both and tries again, three tries in all; after three the case is INCONCLUSIVE and the run cleans up. The INCONCLUSIVE row lists last price, mark price and code per try, and says whether the last price changed between tries; it does not claim a cause. `--case target|stop|both` runs one case alone.
Not verified: that Binance compares a MARK_PRICE stop with the mark price (the basis rule is a hypothesis; the fifth run's last-price evidence is what it rests on), and that `fetch_mark_price` works on the demo routes (the check continues on the last price if it does not).

Proposed fix if it fails (not implemented in this card; a separate card, "Card T"):
- In `reason_when_flat` and in the stop branch of `reconcile_trade`, when the position is flat and the fired order's state is not filled or triggered, decide from the closing fill the bot already reads for pricing (`realized_exit`): a closing fill at or beyond the stored `target_price` (long: at or above, short: at or below, within one tick of tolerance) gives `take_profit_market`; a fill at or beyond the stored stop price gives `exchange_stop_triggered`; a fill in between gives `externally_closed` (a hand close). If the raw status shown by the check separates "fired" from "removed", prefer it and use the fill only as the tie-break.
- Open question for the owner: a hand close at the target price cannot be told from a target fill by price alone. Conservative choice: label it `take_profit_market` so the fresh-signal rule applies (the safer side for re-entry), or `externally_closed` (the safer side for the records). Recommend the first, since the gate only delays a re-entry by one candle.
- Tests for that card: fired target reads canceled, expired, not found; fired stop the same; both fired in one round; hand close mid-range; fill missing (stay `externally_closed` and log it); the fresh-signal gate applies after a target close read as canceled; mutations for each branch.

Not verified: that the closing fill is returned by the trade history on demo within the check's 3 second settle time (the check prints "unknown" when it is not), and that the fills carry no extra fill from another order on the same symbol (the check requires a flat symbol with no open orders, so none is expected).
