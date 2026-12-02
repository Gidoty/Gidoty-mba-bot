# Bot-level demo plan: exchange-held take-profit (PR 147)

Status: plan and owner-run tooling only. Nothing here was run by Claude. No trade was placed, no key was read, no bot logic changed.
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

## 1. Isolation from the live service

The demo runs in its own folder, with its own database, lock file, environment file and process. The helper refuses to touch anything else.

| Item | Live service | Isolated demo | Read from |
|---|---|---|---|
| Working folder | live checkout and state | `~/mba-demo/state` (any folder you choose) holding `demo.env`, `demo.sqlite3`, `demo.lock`, `meter.jsonl`, `.mba-isolated-demo` | helper |
| Database | `DATABASE_URL` (default `sqlite:///./mba_bot.db`, config.py:653) | `sqlite:///<folder>/demo.sqlite3` | config.py:653 |
| Encryption key | `ENCRYPTION_KEY` (config.py:654) | a Fernet key the helper generates into `demo.env`. The live key is never read. | config.py:654 |
| Lock file | `MBA_BOT_LOCK_FILE` (default `./mba_bot.lock`, config.py:700), taken in main.py:34 | `<folder>/demo.lock`, so it cannot collide with the live lock | config.py:700, main.py:34 |
| Process and port | systemd service | a foreground process in your shell. The bot opens no listening port (no `listen`/`bind` in the bot process). The API server is not started. | grep, not proven by running |
| Interpreter | the service's | your own virtual environment (`python -m venv ~/mba-demo/venv`, `pip install -e <checkout>`) or any interpreter that only reads the checkout | |
| Telegram | live bot token | placeholder token `isolated-demo-no-telegram`. The account has no notification target, so `lifecycle._notify` skips (lifecycle.py:207-211). Without a token and chat `strategy_guards.alert_owner` only logs (strategy_guards.py:284). The token must be set because `notifications/__init__.py:13` raises when the channel is telegram and the token is unset. | |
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
9. `force-entry` refuses a non-demo account, a live-flagged account, spot, `EXCHANGE_TAKE_PROFIT` off, an open trade in the database, an existing position, or resting bot orders.

Not verified: that `PYTHON_DOTENV_DISABLED` is honored by the python-dotenv version on your machine (it is by 1.2.3 here). Guard 6 does not depend on it. Not verified: that no live database ever carries user_version 7742001 (it is a number chosen for this tool; SQLite leaves it at 0 by default and Alembic does not use it).

## 2. Creating the demo account and entering keys

You type the keys. Claude never sees them. Keys are never arguments, never printed, never logged and never written in clear.

1. Create the demo API key on Binance Futures demo. Give it trade rights, no withdrawal. Restrict it to your IP if the page offers it.
2. `python ops/testnet/isolated_demo.py setup --dir ~/mba-demo/state --pair BNB/USDT --capital 100`
3. The helper asks for the API key and secret at a hidden prompt (`getpass`). It then:
   - generates a Fernet key for this folder and writes `demo.env` (0600);
   - checks the keys with `fetch_balance` on a sandbox client (nothing stored if refused, balance not printed);
   - creates one customer (`isolated-demo@example.invalid`, paid), one futures account with `demo_enabled_at` set, and a `DemoCredential` row encrypted with the folder's own key;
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

What it bypasses:
- the strategy signal and the closed-candle checks;
- risk sizing against allocated capital (it uses the minimum size);
- the leverage and margin-mode reads and ceilings;
- the pre-entry protection check, strategy guards, the multi-trade risk cap.

What it does not bypass: the kill switch, the one-trade rule, the signal gate after a take-profit close (so step 4.7 tests the real gate), the stop confirmation, and everything from the entry order onward. No bot code knows about this script. Because it skips the entry-side reads, it proves nothing about those reads.

## 4. Checklist: what the demo must observe

Run the bot with `run` and read its log (`demo.log`) plus `status` (trade rows as percent and R only, resting orders).

| # | Observe | Evidence |
|---|---|---|
| 4.1 | Entry fill and stop confirmed before the target | Log: no "exchange take-profit placed" line before the stop is confirmed. DB: `protection_status=protected` while `target_state` is `planned` then `active`. Exchange: `status` lists one resting stop (id ends `s`) before a target (id ends `g1`). |
| 4.2 | Target placed and read back | Log: `exchange take-profit placed at <price> (CONTRACT_PRICE)`. DB: `target_price` = entry + R rounded to tick (long), `target_seq=1`, `target_state=active`, `target_fails=0`. Exchange: the target is `TAKE_PROFIT_MARKET`, closePosition, CONTRACT_PRICE. |
| 4.3 | Target fills: books once, cancels the stop | DB: one closed trade row, `close_reason=take_profit_market`, `exit_price` near target, r_multiple about 1.0 less costs. Exchange: no resting orders on the symbol, position 0. Log: no second close line. If the market does not reach the target, move the market for it by hand only on demo (see 4.5 for a hand close, which is a different test). |
| 4.4 | Stop fills: books once, cancels the target | Use `--r-pct 0.2` and wait, or place the demo stop close by letting price fall. DB: `close_reason=exchange_stop_triggered` (the stop's label), one row. Exchange: no resting orders. Telegram label (never sent here): "stop-loss triggered at Binance". |
| 4.5 | Hand close and leftover sweep | Close the position by hand in the demo web UI. Log: `leftover_cancelled: <n> bot conditional order(s) on <pair> after the trade closed` or `cancelling a bot conditional order (<why>)`. Exchange: `status` shows no resting bot orders afterwards. Note: the 10 minute sweep is driven by the recovery loop, so see section 0. Stop rule: if an order survives 10 minutes, record it and run `cleanup`. |
| 4.6 | Stop and target firing in one round | Cannot be forced on demo. Covered offline with the fake exchange (tests in PR 147). Record "not observed". If both ever fire, expect one row, label of the stop. |
| 4.7 | New entry blocked in the same candle after a take-profit close, allowed in a later candle | After 4.3, run `force-entry` again inside the same 1h candle. Expect refusal and the log line `not entering <pair>: the last trade on this pair and strategy was closed by its take-profit and no new candle has opened (a fresh signal is required)`, no order sent. Run `force-entry` again after the next hour opens: allowed. Timing: enter near :50, expect the block until :00 of the next hour (the bucket is the strategy timeframe, default 1h). Note `force-entry` has no strategy id of its own, so confirm in the first run which strategy id the trade carries and that the gate used the same one. |
| 4.8 | Placement failure path | Run `fill-slots --leave 1` while flat. It places non-bot conditional orders (prefix `chkfill`, minimum size, trigger 35 percent below price) until Binance refuses, then frees one slot. Then `force-entry`: the stop takes the free slot, the target is refused. Expect the log `exchange take-profit placement failed (<reason>), try 1 of 3`, tries 2 and 3 on later rounds, then `target_state=take_profit_unavailable`, `target_fails=3`, trade still open with its stop, nothing force-closed. The demo limit is unknown (27 conditional orders were accepted without refusal in the earlier run). If `fill-slots` reaches its cap of 150 without a refusal, this path cannot be provoked on demo, so record "not provokable". It cancels every filler it placed. `cleanup` also cancels `chkfill` orders. |
| 4.9 | Setting switched off while a target trade is open | Open a trade with the target on. Stop the bot (Ctrl-C), set `EXCHANGE_TAKE_PROFIT=false` in `demo.env`, run `guard`, start `run`. Expect the target to still be validated every round (stored rows govern): delete the target with `break --role target` and see it repaired; the log shows `the resting target does not match the plan (...)`. Restore `EXCHANGE_TAKE_PROFIT=true` afterwards. Then open a new trade with the setting off and expect no target. |
| 4.10 | Restart while a target trade is open | Ctrl-C the process, start `run` again. Expect the trade to be loaded as is, no second target, `target_seq` unchanged unless repaired, `status` shows one stop and one target. Delete the target after restart with `break --role target` and expect a repair (a new id with a higher sequence). On a build without Card S, start-up recovery skips the demo trade (section 0), so repair comes from the main loop; with Card S it comes from the start-up recovery too. |
| 4.11 | Stop repaired too | `break --role stop`. Expect `the resting stop does not match the trade (...)` and a new stop. The position must not stay without a stop longer than one main-loop round plus the repair call. |

Stop rule for every step: if the position has no stop on the exchange and the bot does not repair it within 3 main-loop rounds (90 s), stop the bot, run `cleanup`, and report the log. A missing stop is the one result that ends the demo.

## 5. Measurements

1. `weigh` (bot stopped, one open trade with a target): the used-weight change per call of the open-orders call and of the position read, and the implied weight per minute of the 15 s check (8 requests per minute, so 4 times the sum of the two per-call weights). Earlier owner run: open-orders weight 1 per call, median 347 ms. The position read has not been measured.
2. `meter-summary` after a run: request counts per path per minute, failures, the median latency and the highest `x-mbx-used-weight-1m` seen in any minute. The meter records the URL path only, never query strings or signatures.
3. `break --role target|stop`: seconds from the cancel to a new resting order with a new client id. It cancels exactly one order and reads back every second until the replacement shows.
4. Limits to read the result against: a Binance request weight cap of 2400 per minute is published for the main API (Binance documentation, not read in this session, verify before relying on it).

Until Card S is merged and deployed only the main loop is measured (section 0). The 15 s check can be measured only on a build that contains Card S, because only then does the recovery loop reach demo trades.

## 6. Run sheet

Which build to run (all steps below): the integration branch `demo/exchange-take-profit-integration` (main plus PR 147, PR 149 and PR 148, merged in that order). Do NOT run the isolated bot-level demo from PR 147 or PR 148 alone: PR 147 without PR 149 treats every healthy resting target as wrong and replaces it every round (section 9), and without PR 149 the recovery loop does not handle demo trades (section 0). `git fetch origin && git checkout demo/exchange-take-profit-integration`, and note `git rev-parse --short HEAD` in your results.

Step 0 (before anything else): the final-state check, section 9
0a. `export DEMO_API_KEY=...` and `export DEMO_API_SECRET=...` typed in your own shell (hidden entry, for example `read -s DEMO_API_KEY; export DEMO_API_KEY`). Never put them in a file or on the command line.
0b. `python ops/testnet/check_exchange_target_states.py --symbol BNB/USDT --out target_states.txt`. Type yes. Options (defaults unchanged): `--near 0.0004` is how far the firing order rests from the price, as a fraction (0.0004 is 0.04 percent), allowed 0.0002 to 0.005; `--wait 180` is the seconds each case waits for a trigger, allowed 30 to 900. Values outside the range are refused before any request. Use them when a case ends INCONCLUSIVE ("neither trigger was reached") on a quiet market: first `--wait 600`, then `--near 0.001 --wait 600`. A larger `--near` fires sooner and costs only a larger slippage on a minimum demo position. The values used are printed in the results table (row "options"). The check never places a trigger closer than 2 ticks to the last price, so Binance cannot refuse one as already met (-2021, -4142). It needs the symbol flat with no open orders and refuses otherwise. Stop rule: any UNEXPECTED, INCONCLUSIVE or FAIL line ends the run; paste the table back. Do not start the bot-level demo until the table is read.
0c. `unset DEMO_API_KEY DEMO_API_SECRET`.
0d. Run step 0 ONCE MORE from the integration branch after the first run. A PASS on the rows "target_mismatches on the healthy resting order" and "stop_mismatches on the healthy resting order" is the real-data check of the Card S fix. Paste both tables.

Setup (once)
1. `python -m venv ~/mba-demo/venv && . ~/mba-demo/venv/bin/activate && pip install -e <checkout>`. Stop if pip fails.
2. `python ops/testnet/isolated_demo.py setup --dir ~/mba-demo/state --pair BNB/USDT --capital 100`. Stop if it refuses the keys.
3. `python ops/testnet/isolated_demo.py guard --dir ~/mba-demo/state`. Stop unless it prints PASS.

Each session
4. Confirm the live service is untouched (you do this in your own shell; nothing here touches it).
5. `python ops/testnet/isolated_demo.py run --dir ~/mba-demo/state 2>&1 | tee ~/mba-demo/state/demo.log` in terminal A.
6. In terminal B: `status`, then `force-entry --side long --r-pct 0.5`, then `status`. Stop if no stop rests after one main-loop round.
7. Work through the checklist 4.1 to 4.11 in order. Mark each PASS, FAIL or not observed.
8. After step 4.8: `cleanup` and confirm no `chkfill` orders remain.
9. Measurements: stop the bot, `weigh`, then `meter-summary`.

Cleanup (always, also after any stop)
10. Ctrl-C the bot. `python ops/testnet/isolated_demo.py cleanup --dir ~/mba-demo/state` and type yes. It cancels bot-prefixed and `chkfill` orders and market-closes the position (reduce only). It must report 0 bot orders and 0 position left.
11. Confirm in the demo web UI: flat, no open orders.
12. `status` shows no open trade. To start over, delete the folder.

Results table to paste back whole

| Step | Result (PASS / FAIL / not observed) | Evidence (log line, DB field, exchange state) |
|---|---|---|
| 0 state check, case 1 (target fires): which filled; target and stop state (bot and raw); bot reason | | |
| 0 state check, case 2 (stop fires): same fields | | |
| 0 state check, resting orders raw (closePosition, reduceOnly, workingType, priceProtect, timeInForce) and the two mismatch rows | | |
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
- lifecycle.py:207-211 `_notify` skips when there is no notification target.
- strategy_guards.py:284 `alert_owner` only logs without a token and an owner chat.
- trader.py:162 and :177 main path handles demo; trader.py:2503-2508 and :2544-2547 recovery paths do not.
- account.py (about :760 to :860) demo-credential routes check keys with `fetch_balance` on a sandbox client.
- exchange_target.py log lines as quoted in section 4.
- Section 9: exchange_target.py `reason_when_flat`; lifecycle.py:1436-1440 (stop rule); venue.py:997-1015 (`closed` becomes `triggered`, other statuses pass through) and :1033-1049 (`get_protection`); `signal_already_used` keys on the two take-profit reasons.

Not verified:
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
- Case 2 (the stop fires): NOT yet tested. The run stopped before it: the market passed the near stop trigger between the price read and the order, Binance refused the stop with code -2021, and the script ended with an unexpected error. The script now reads a fresh price right before each trigger and retries (section 9, "What the check prints now").
- Card T (reason from fills) is NOT needed for the target case on this evidence. It stays a proposal for the stop case, pending the result of case 2.
- Finding 1, CONFIRMED ON DEMO FOR RESTING ORDERS (owner's fourth run, commit 471ee18, BNB/USDT demo, `--near 0.0008 --wait 300`): resting STOP_MARKET and TAKE_PROFIT_MARKET orders from `fetch_open_orders` both report `closePosition=true` AND `reduceOnly=true`, although the bot sent no reduceOnly. workingType was MARK_PRICE for the stop and CONTRACT_PRICE for the target; priceProtect false; timeInForce GTE_GTC; quantity 0.0; algoStatus NEW. On the build WITHOUT the Card S fix, `target_mismatches` returned `['reduce_only']` for the healthy resting target (FAIL) and `stop_mismatches` returned none (PASS). So the old comparison would have cancelled, re-numbered and re-placed every healthy target every round. The Card S fix (PR 149) is needed on real Binance data, and PR 147 must not ship without PR 149. Case 1 of that run ended INCONCLUSIVE (no trigger reached in 300 s) and case 2 was not reached, so the final-state results above (case 1 on the third run) are the only final-state evidence so far.
- Still NOT verified after the fourth run: case 2 (stop fires) final states; that the fix makes `target_mismatches` PASS on real data (rerun the check from the integration branch, section 6 step 0); a healthy target staying put over many rounds on demo.

### What the check prints now

Right after both orders are placed (before the position closes), per case: the raw resting orders from `fetch_open_orders` (trigger=True) with orderType, side, closePosition, reduceOnly, workingType, priceProtect, timeInForce and the trigger visible and the whole raw `info` uncut; what `venue.list_open_conditional_bot_orders` returns for them; and what `target_mismatches` and `stop_mismatches` return for each healthy resting order (PASS when empty, FAIL with the list otherwise). A FAIL on a healthy order ends the run as not clean. On a build without the Card S fix, a resting target that Binance reports with reduceOnly=true shows as a FAIL here: that is the evidence the fix is needed.
Each trigger is placed on the correct side of a price read immediately before its order. A refusal as already met (-2021, -4142) re-reads the price and tries again, three tries in all; after three the case is INCONCLUSIVE (the three prices and codes are printed), and the run cleans up.

Proposed fix if it fails (not implemented in this card; a separate card, "Card T"):
- In `reason_when_flat` and in the stop branch of `reconcile_trade`, when the position is flat and the fired order's state is not filled or triggered, decide from the closing fill the bot already reads for pricing (`realized_exit`): a closing fill at or beyond the stored `target_price` (long: at or above, short: at or below, within one tick of tolerance) gives `take_profit_market`; a fill at or beyond the stored stop price gives `exchange_stop_triggered`; a fill in between gives `externally_closed` (a hand close). If the raw status shown by the check separates "fired" from "removed", prefer it and use the fill only as the tie-break.
- Open question for the owner: a hand close at the target price cannot be told from a target fill by price alone. Conservative choice: label it `take_profit_market` so the fresh-signal rule applies (the safer side for re-entry), or `externally_closed` (the safer side for the records). Recommend the first, since the gate only delays a re-entry by one candle.
- Tests for that card: fired target reads canceled, expired, not found; fired stop the same; both fired in one round; hand close mid-range; fill missing (stay `externally_closed` and log it); the fresh-signal gate applies after a target close read as canceled; mutations for each branch.

Not verified: that the closing fill is returned by the trade history on demo within the check's 3 second settle time (the check prints "unknown" when it is not), and that the fills carry no extra fill from another order on the same symbol (the check requires a flat symbol with no open orders, so none is expected).
