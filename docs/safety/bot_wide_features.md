# One bot, one set of features: no account is special

Owner rule: we build the Metabridge bot, not any particular account. One code path for every account; nothing is switched on for one account only. Written from `main` at `da8332c`.

## 1. Inventory: every place a feature, setting, strategy or limit could differ between accounts

"Grant" means: a value written for one account (by the owner, an admin or the database) that gives that account something the bot does not give the others.

| # | Where | What it did | Verdict |
|---|---|---|---|
| 1 | `trading_accounts.extra_strategies` read by `multi_trade.account_strategies` (`multi_trade.py:34`), 10 call sites in `trader.py` (entries for Donchian and RSI, Auto Select, paper multi-trade, live multi, the strategy scan), `setup_advice.py:281`, `strategy_availability.selection` | A new strategy traded only for an account that held its id. **A grant.** One account held `donchian_breakout_v1,rsi_mr_v1`, four held none. | **Removed.** Replaced by one bot-level setting (section 2). The column is kept but nothing reads it. |
| 2 | `admin_actions.set_strategies` and `POST /admin/customers/{ref}/strategies` | An admin wrote `extra_strategies` for one account (override). **A grant tool.** | **Removed**, with its entry in the admin screen. |
| 3 | `PUT /api/account/strategies`, `CUSTOMER_STRATEGY_CHOICE`, `STRATEGY_DONCHIAN_AVAILABLE`, `STRATEGY_RSI_AVAILABLE` | A customer picked strategies for their own account, limited by availability flags. | **Removed** (no per-account choice). The GET stays and shows the bot's set. The three env values and their dashboard settings are retired; setting them has no effect. |
| 4 | `NEW_ACCOUNT_STRATEGIES`, `strategy_availability.default_for_new`, `account.py` account creation | Gave a NEW account an opt-in at creation. | **Removed.** |
| 5 | `tiers_probe.account_lines` | Printed the opt-in per account. | Line removed. |
| 6 | `TradingAccount.pair_list`, `live_slots`, `pair_selection_mode`, `daily_loss_limit_usd`, `allocated_capital`, `risk_pct`, leverage cap, `paper_balance` | Customer settings. Every account has them, the same API and the same limits apply (`live_multi.slots_refusal`, `risk_limits`, `leverage`). Not a grant: nobody gets a higher ceiling than the bot's. | **Kept.** A comment in `models.py` still calls `pair_list` "set by the owner in the database"; the account API (`account.py:221`) writes it for any account. |
| 7 | `demo_enabled_at`, `live_bypass_accepted_at`, `live_trading_enabled_at`, `trial_ends_at`, `bot_started_at` | Per-account life-cycle state the customer or the billing flow sets through the same code for everyone (trial, demo, live switch). | **Kept.** State, not a feature grant. `ADMIN_*` actions that touch them are audited and available for any account. |
| 8 | `ADMIN_EMAILS` (`admin_auth.py`) | Who may use the admin screens: a list of e-mails in the environment. | **Kept.** It controls access to the admin tool, not what an account may trade. It is the only place an e-mail decides anything. |
| 9 | Environment values (`LIVE_DONCHIAN`, `LIVE_RSI_MR`, `DONCHIAN_ENABLED`, `RSI_MR_ENABLED`, `LIVE_MULTI_POSITION`, `PROFIT_LOCK_R`, guards, limits) | Bot-wide by construction: one value for the whole process. | **Kept.** |
| 10 | Any check of an account id, name, e-mail or bot code to decide a feature | None found in `src/` besides the admin list in 8 (searched for `account.id ==`, `email ==`, `bot_code ==`, owner names). A test now fails if one appears (`tests/test_bot_wide_strategies.py`). | none |

## 2. What replaces it

One setting: **`ENABLED_STRATEGIES`** (also editable in the operator settings as `enabled_strategies`). A comma separated list of `ema`, `donchian`, `rsi` (the full strategy ids are accepted too). EMA is always on. **Default `ema`, EMA only, exactly today's default.** `ema,donchian,rsi` allows all three. An unknown token is ignored, so a typo never enables anything.

A strategy then trades for **every** account the same way when: it is in `ENABLED_STRATEGIES`, and its own switches are on as before (`DONCHIAN_ENABLED` and `LIVE_DONCHIAN`, `RSI_MR_ENABLED` and `LIVE_RSI_MR`; PAPER accounts need only the first of each pair). Nothing else changed: the single-slot priority (Donchian, then EMA, then RSI), `NEW_STRATEGY_GUARDS_MODE`, `LIVE_MULTI_POSITION` rules, the kill switch and the daily loss limit all run exactly as before, per strategy and per account, on the same code.

**No per-account narrowing was built.** The card allows one only if it can be shown never to grant anything. A narrowing would need a new column, a screen and tests for little use while no customers are registered; it can be added later as a pure subtraction (`allowed = bot_set minus account_off`). Until then an account cannot turn a strategy off for itself.

An open trade is always managed by the strategy that opened it, even if the setting later removes that strategy (as before): exits are never disabled by the setting.

## 3. Existing rows

The old `extra_strategies` values **stop mattering the moment the new code runs**: nothing reads the column. On the day this is deployed with `ENABLED_STRATEGIES` unset (EMA only), the account that held `donchian_breakout_v1,rsi_mr_v1` loses that behaviour, because the owner decided no account is special. To keep Donchian and RSI trading, the owner sets `ENABLED_STRATEGIES=ema,donchian,rsi`, which then applies to all accounts.

The owner may also clear the old values with a data step he runs himself: `ops/db/retire_extra_strategies.py --db ... ` (report only) and then `--apply --backup old_values.csv` (writes the old values to a file, then sets the column to NULL in one transaction). It changes no behaviour. It needs no Alembic migration and Claude does not run it.

## 4. What the owner must do, in order
1. Decide `ENABLED_STRATEGIES` (default `ema`).
2. Deploy, with the variable set as decided; restart.
3. Optional: the data step above, after a backup.
