# Strategy availability: RETIRED

Per-account opt-in (`trading_accounts.extra_strategies`), customer choice (`CUSTOMER_STRATEGY_CHOICE`, `PUT /api/account/strategies`), availability flags (`STRATEGY_DONCHIAN_AVAILABLE`, `STRATEGY_RSI_AVAILABLE`), the new-account default (`NEW_ACCOUNT_STRATEGIES`) and the admin override were removed. They have no effect, and setting those variables does nothing.

One setting replaces all of them: **`ENABLED_STRATEGIES`** (`ema`, `donchian`, `rsi`, comma separated; default `ema`, EMA only), the same for every account. A strategy trades when it is in that list and its own switches are on (`DONCHIAN_ENABLED` and `LIVE_DONCHIAN`, `RSI_MR_ENABLED` and `LIVE_RSI_MR`). `GET /api/account/strategies` still exists, read only, and shows the bot's set.

See `bot_wide_features.md` for the reasoning, what happened to existing values, and the owner's optional data step.
