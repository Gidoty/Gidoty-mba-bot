"""Which strategies the bot trades (docs/safety/bot_wide_features.md). Pure functions over the settings; no account row is read.

The bot enables strategies for EVERY account at once (ENABLED_STRATEGIES, default EMA only). A strategy then trades when, in addition, the operator's live switch for it is on (LIVE_DONCHIAN, LIVE_RSI_MR) and its own
enable switch (DONCHIAN_ENABLED, RSI_MR_ENABLED) is on, exactly as before. There is no per-account opt-in, no customer choice and no admin override."""
from __future__ import annotations

from .multi_trade import EMA_STRATEGY_ID, NEW_STRATEGY_IDS, bot_strategies

DONCHIAN, RSI = "donchian_breakout_v1", "rsi_mr_v1"
NAMES = {EMA_STRATEGY_ID: "EMA crossover", DONCHIAN: "Donchian breakout", RSI: "RSI mean reversion"}


def enabled(settings) -> tuple[str, ...]:
    """The strategies the bot has enabled, in a fixed order, EMA first. The same for every account."""
    on = bot_strategies(settings)
    return (EMA_STRATEGY_ID,) + tuple(s for s in NEW_STRATEGY_IDS if s in on)
