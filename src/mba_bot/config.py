"""Central configuration, loaded from environment variables.

Every tunable used by strategy/risk/scheduler code lives here so behaviour
can be changed per-deployment without touching code. Customer-specific
settings (pair, market type, risk %) live in the database instead -
this module only holds defaults and operational knobs.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

from . import leverage as leverage_module
from . import foreign_orders as foreign_orders_module
from . import risk_limits as risk_limits_module

load_dotenv()


def _lock_watch_seconds(raw: str | None) -> float:
    """LOCK_WATCH_SECONDS: unset or unreadable = 3 (on), 0 or negative = off. A typo never stops the service from starting (observation only)."""
    try:
        return max(0.0, float(raw)) if raw not in (None, "") else 3.0
    except (TypeError, ValueError):
        return 3.0


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _grace_days_from_env() -> int:
    raw = os.environ.get("SUBSCRIPTION_GRACE_DAYS")
    if raw is None:
        return 5
    try:
        return max(0, min(60, int(raw)))
    except ValueError:
        return 5


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _live_default_slots_from_env() -> int:
    """LIVE_DEFAULT_SLOTS: 1 to 3, default 1. Unset, empty, malformed or out of range is clamped (malformed is 1): a typo never opens more than the owner chose."""
    try:
        value = int((os.environ.get("LIVE_DEFAULT_SLOTS") or "1").strip())
    except ValueError:
        return 1
    return min(3, max(1, value))


def _lock_r_from_env(name: str) -> float:
    """The +1R profit lock's activation, in R. Unset, empty, malformed, zero, negative or not finite is 0 = OFF, so a typo can never switch the lock on. Clamped to 0.25..50 when on."""
    import math

    try:
        value = float((os.environ.get(name) or "0").strip())
    except ValueError:
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return min(50.0, max(0.25, value))


SUPPORTED_PAIRS = ("BTC/USDT", "ETH/USDT", "BNB/USDT", "XRP/USDT")
# Not tradeable yet - CORE isn't listed on Binance. Shown in the
# frontend's pair selector as a disabled "coming soon" option; never
# added here, since accepting it would let an account get created for a
# pair the exchange integration can't actually trade.
UPCOMING_PAIRS = ("CORE/USDT",)
# Additional USD-M Futures markets, selectable MANUALLY only and only while
# `Settings.futures_pair_expansion` is on (FUTURES_PAIR_EXPANSION, off by default).
# Spot never gets them, and Auto Select never scans them: see `manual_pairs` /
# `auto_pairs` - the one place the two universes are defined.
FUTURES_EXTRA_PAIRS = ("SOL/USDT", "DOGE/USDT", "SUI/USDT", "LINK/USDT", "ADA/USDT", "LTC/USDT")
# Every pair name the API will ever accept at all (validation of the NAME only;
# whether a pair is selectable for a given market is decided by `manual_pairs`).
ALL_KNOWN_PAIRS = SUPPORTED_PAIRS + FUTURES_EXTRA_PAIRS
SUPPORTED_MARKET_TYPES = ("spot", "futures")


def manual_pairs(market_type: str, *, futures_expansion: bool) -> tuple[str, ...]:
    """The pairs a customer may choose by hand. Today's four everywhere; the
    extra Futures markets only for Futures and only when the expansion is on."""
    if market_type == "futures" and futures_expansion:
        return SUPPORTED_PAIRS + FUTURES_EXTRA_PAIRS
    return SUPPORTED_PAIRS


def auto_pairs(market_type: str) -> tuple[str, ...]:
    """The pairs Auto Select scans. Deliberately NOT a function of any flag or
    market: the original four, always. Extra markets are manual-only."""
    return SUPPORTED_PAIRS
SUPPORTED_NOTIFICATION_CHANNELS = ("telegram", "whatsapp")


_VERIFY_ENFORCE = ("1", "true", "yes", "on", "enforce")
_VERIFY_OFF = ("", "0", "false", "no", "off")


def parse_ipn_mode(raw: str | None) -> str:
    """off | observe | enforce. Anything unrecognised is OFF, never enforce by accident."""
    value = (raw or "").strip().lower()
    return value if value in ("observe", "enforce") else "off"


def _price_from_env(raw: str | None) -> str:
    """The USD price as a decimal string. Unset or empty is the default, 10 (the owner's decision). A malformed, zero or negative value is NOT replaced by 10: it returns "" so that the checkout refuses to create
    an invoice (billing/nowpayments.price_problem) instead of silently charging a price nobody chose."""
    from decimal import Decimal, InvalidOperation
    text = (raw or "").strip()
    if not text:
        return "10"
    try:
        value = Decimal(text)
    except InvalidOperation:
        return ""
    return str(value) if value.is_finite() and value > 0 else ""


def _tolerance_from_env(raw: str | None) -> float:
    """The underpay tolerance in percent: 0 to 10, malformed or out of range means the decided 1.0."""
    try:
        value = float((raw or "1.0").strip())
    except ValueError:
        return 1.0
    return value if 0.0 <= value <= 10.0 else 1.0


def parse_verify_mode(raw: str | None) -> str:
    """off | log | enforce. Anything unrecognised is OFF (today's behaviour), never enforce by accident."""
    value = (raw or "").strip().lower()
    if value in _VERIFY_ENFORCE:
        return "enforce"
    return "log" if value == "log" else "off"


def verify_mode_is_unrecognised(raw: str | None) -> bool:
    value = (raw or "").strip().lower()
    return value not in _VERIFY_ENFORCE + _VERIFY_OFF + ("log",)


_GUARD_ENFORCE = ("1", "true", "yes", "on", "enforce")
_GUARD_OFF = ("0", "false", "no", "off")
GUARD_MODES = ("off", "observe", "enforce")


def parse_strategy_timeframe(name: str, raw: str | None) -> str:
    """RSI_MR_TIMEFRAME / DONCHIAN_TIMEFRAME: a supported candle size, otherwise 1h and a warning in the journal (audit L4)."""
    from .rsi_mr import normalize_timeframe

    value, ok = normalize_timeframe(raw)
    if not ok and (raw or "").strip():
        logging.getLogger(__name__).warning("%s=%r is not a supported timeframe; using 1h", name, (raw or "")[:20])
    return value


def parse_strategy_guards_mode(raw: str | None) -> str:
    """off | observe | enforce for the strategy guards. UNSET, empty or unrecognised is OFF: this family changes what a customer's bot
    does only when the owner asks for observe or enforce by name. Never enforce by accident."""
    value = (raw or "").strip().lower()
    return value if value in ("observe", "enforce") else "off"


def _r_multiple_from_env(name: str) -> float:
    """A number of R (multiples of the initial stop distance) for a profit rule. Unset, empty, malformed, zero, negative or not finite is 0 = OFF, so a typo can never switch a rule on. Clamped to 0.25..50 when on."""
    import math

    raw = os.environ.get(name)
    try:
        value = float((raw or "0").strip())
    except ValueError:
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return min(50.0, max(0.25, value))


def _fraction_from_env(name: str) -> float:
    """A fraction between 0.1 and 0.95. Unset, empty, malformed, zero, negative or not finite is 0 = OFF, so a typo can never switch the alert on."""
    import math

    try:
        value = float((os.environ.get(name) or "0").strip())
    except ValueError:
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return min(0.95, max(0.1, value))


def parse_signups_mode(raw: str | None) -> str:
    """open | closed for creating NEW customer accounts (docs/commercial_readiness.md). Unset or empty is open, so nothing changes by default. Any other value that is not "open" is closed: a
    mistyped value must never leave registration open to strangers while the operator thinks it is shut."""
    value = (raw or "").strip().lower()
    return "open" if value in ("", "open") else "closed"


def parse_email_transport(raw: str | None) -> str:
    """off | smtp | http. Unset, empty or anything else is off: a typo can never start sending mail."""
    value = (raw or "").strip().lower()
    return value if value in ("smtp", "http") else "off"


def parse_smtp_security(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    return value if value in ("ssl", "none") else "starttls"


def parse_enabled_strategies(raw: str | None) -> str:
    """The strategies the whole bot may trade (docs/safety/bot_wide_features.md): a comma separated list of ema, donchian, rsi (the full ids are accepted too). EMA is always on. Unset, empty or a token that is
    not one of the three is ignored, so a typo can never enable a strategy: the default is `ema` (EMA only). The result is canonical: `ema`, `ema,donchian`, `ema,rsi` or `ema,donchian,rsi`."""
    names = {"ema": "ema", "ema_cross_atr_v1": "ema", "donchian": "donchian", "donchian_breakout_v1": "donchian", "rsi": "rsi", "rsi_mr_v1": "rsi"}
    got = {names[t] for t in ((p.strip().lower()) for p in (raw or "").split(",")) if t in names}
    return ",".join(["ema"] + [n for n in ("donchian", "rsi") if n in got])


def parse_guard_mode(raw: str | None) -> str:
    """off | observe | enforce for the protection guards. Unset or empty is the default, observe. An unrecognised
    value is also observe (visible in the logs, blocks nothing), never silently off and never enforce."""
    value = (raw or "").strip().lower()
    if value in _GUARD_ENFORCE:
        return "enforce"
    if value in _GUARD_OFF:
        return "off"
    return "observe"


def guard_mode_is_unrecognised(raw: str | None) -> bool:
    value = (raw or "").strip().lower()
    return value not in ("", "observe") + _GUARD_ENFORCE + _GUARD_OFF


@dataclass(frozen=True)
class Settings:
    database_url: str
    encryption_key: str | None = field(repr=False)

    poll_interval_seconds: int
    timeframe: str
    ohlcv_limit: int

    trial_days: int

    ema_fast_period: int
    ema_slow_period: int
    atr_period: int
    atr_stop_multiplier: float
    # ATR must be at least this fraction of its own rolling average for a
    # crossover signal to be traded; below it the market is considered flat
    # / range-bound and the signal is skipped.
    atr_flat_threshold: float
    atr_rolling_window: int

    risk_pct_default: float
    risk_pct_max: float

    # Caps notional exposure (quantity * entry_price) at
    # `effective_capital * max_notional_multiplier` for every live entry
    # - see risk.apply_exposure_ceiling for the exact formula and why it
    # exists (a tight ATR stop alone has no limit on how large the
    # risk-% formula can size a position). 1.0 is the natural, no-op
    # value for Spot (you can never spend more than you have there).
    # Deliberately independent of whatever leverage is actually
    # configured on the exchange account - see risk.apply_margin_ceiling
    # for the separate check that does use the real, read-only leverage
    # value. Conservative default: well under what even 1x-leveraged
    # Spot would ever hit, but gives Futures some genuine room before
    # the ceiling binds - an operator decision, not a mathematical one,
    # so it is intentionally configurable rather than hardcoded.
    max_notional_multiplier: float

    # Shared platform-level non-production Binance keys used for every
    # account's paper-trading trial - never exposed to customers. Split by
    # market type because they are separate Binance systems with separate
    # key registrations; a key issued on one is not valid on the other:
    #   Spot    -> Spot Testnet (testnet.binance.vision):
    #              TESTNET_SPOT_API_KEY / TESTNET_SPOT_API_SECRET
    #   Futures -> Binance Futures DEMO TRADING (demo-fapi.binance.com), keys
    #              created in a Binance account's Demo Trading API management:
    #              DEMO_FUTURES_API_KEY / DEMO_FUTURES_API_SECRET
    # The legacy Futures Testnet (testnet.binancefuture.com) is no longer
    # supported by ccxt; TESTNET_FUTURES_* are NOT read (see
    # warn_about_legacy_futures_testnet_env). A customer's own key
    # (ApiCredential) is only ever used once an account reaches LIVE - see
    # models.py/onboarding.py.
    testnet_spot_api_key: str | None = field(repr=False)
    testnet_spot_api_secret: str | None = field(repr=False)
    demo_futures_api_key: str | None = field(repr=False)
    demo_futures_api_secret: str | None = field(repr=False)
    paper_starting_balance: float

    telegram_bot_token: str | None = field(repr=False)
    telegram_bot_username: str | None
    whatsapp_provider_token: str | None = field(repr=False)

    # --- web API (api/) ---
    jwt_secret: str | None = field(repr=False)
    jwt_algorithm: str
    jwt_expires_minutes: int
    frontend_origin: str
    # False only for local HTTP development/tests - a deployed instance
    # must keep this True so the session cookie is never sent over plain
    # HTTP.
    cookie_secure: bool

    # Paystack: one secret key both signs API calls and verifies webhook
    # signatures (HMAC-SHA512 over the raw body) - no separate webhook
    # secret like Stripe has. `paystack_amount` is in the currency's
    # lowest unit (kobo for NGN), matching Paystack's own API.
    paystack_secret_key: str | None = field(repr=False)
    paystack_amount: int
    paystack_currency: str

    # --- exchange-side protective stop / lifecycle (venue.py, lifecycle.py) ---
    # Attempts to place AND verify the resting protective stop after a
    # confirmed entry fill, only for errors that are plausibly transient.
    # A deterministic rejection (see lifecycle._is_transient) never retries.
    protection_max_attempts: int = 3
    protection_retry_delay_seconds: float = 2.0
    # How long to poll an entry order whose response was lost/incomplete
    # before leaving it for the reconciler (never re-sent either way).
    entry_resolve_attempts: int = 5
    entry_resolve_delay_seconds: float = 1.0
    # An entry that has no exchange order at all (client id unknown to
    # Binance) is only voided once it is at least this old - a request
    # that timed out client-side may still be in flight at Binance.
    entry_unknown_void_after_seconds: int = 180
    # Spot STOP_LOSS_LIMIT only: the limit sits this % below the trigger
    # so a fast move still has room to fill (see venue.SpotVenue).
    spot_stop_limit_buffer_pct: float = 0.5
    # Software backstop: a resting stop that the price has run past by
    # more than this % without the exchange having fired it is treated as
    # failed, and the trade is closed through the normal exit lease.
    protection_software_grace_pct: float = 0.5
    # Fast reconciliation loop for trades in an unhealthy state
    # (scheduler.run_recovery_forever).
    recovery_interval_seconds: int = 15
    # Spot STOP_LOSS_LIMIT only: how often the price of every open
    # stop-limit-protected position is compared with its trigger (one cheap
    # public ticker call per distinct symbol per pass, shared by all
    # customers); only a position whose price has reached its trigger gets
    # authenticated exchange calls. Floor is the recovery loop's own tick.
    stop_limit_monitor_interval_seconds: int = 15
    # Single-instance guard (main.py); a second scheduler process refuses
    # to start while this file is locked.
    lock_file: str = "./mba_bot.lock"
    # Scheduler concurrency (scheduler.py). Accounts are processed
    # concurrently - network I/O overlaps - but at most this many cycles run at
    # once, because each one holds a database connection for its whole
    # duration (SQLAlchemy's default pool is 5 + 10 overflow, shared with the
    # API). Keep it well under that.
    max_concurrent_cycles: int = 6
    # A cycle still running after this many seconds is reported (never
    # cancelled - it may be mid-order) and no longer holds up the round: the
    # other accounts carry on, and this one is skipped until it finishes.
    cycle_watchdog_seconds: int = 120
    # Master switch for the Futures pair expansion (extra manual-only pairs and
    # the capital-based availability marking / Auto skip). OFF by default:
    # with it off every code path behaves exactly as before the feature existed.
    futures_pair_expansion: bool = False
    # Research telemetry (telemetry.py): per-trade context and a decision log,
    # written to two separate tables and never read by the trading path. OFF by
    # default: with it off no telemetry code runs and behaviour is unchanged.
    trade_telemetry: bool = False
    # Pre-entry protection check (risk.assess_stop_viability): before a live Futures entry, estimate from the symbol's
    # Binance leverage brackets how far liquidation is from entry and refuse the entry when the ATR stop would not
    # sit safely inside that distance (a stop beyond liquidation can never be placed, so such an entry only opens
    # and immediately closes). Three modes, each for its own guard:
    #   off      do nothing
    #   observe  evaluate and record what WOULD be refused (decision log + journal); never block, alert or set an error
    #   enforce  refuse the entry, record it, alert once per window
    # Default observe. An unrecognised value is treated as observe (and logged at startup), never as enforce or off.
    protection_precheck_mode: str = "observe"
    # Lower bound on the effective maintenance-margin rate used by the check, whatever the bracket data says.
    precheck_min_maint_rate: float = 0.005
    # The stop must lie within this fraction of the estimated liquidation distance (the rest is the buffer).
    precheck_stop_safety_fraction: float = 0.75
    # Cross margin only: the share of the allocated/free capital counted as collateral for this position.
    precheck_cross_collateral_factor: float = 0.9
    # Highest leverage the pre-check accepts as plausible (Binance's current maximum is 125). Only the pre-check
    # applies the 1..max range; the leverage READ accepts any positive finite number, exactly as before the guards.
    precheck_max_leverage: float = 125.0
    # The pre-entry check reads Binance's brackets fresh on every entry. When that read fails, the last known good table for the same account and symbol may stand in for it while it is no older than this many
    # seconds (never for a position value outside that table, and never when the fresh read worked). 0 = never use a stored table (every failed read refuses the entry). docs/safety/pre_entry_protection_check.md.
    precheck_tiers_cache_max_age_seconds: float = 21600.0
    # Opportunity ledger (docs/safety/opportunity_ledger.md): False = off (default). True: one decision_log row (stage "opportunity") per account, strategy, pair and closed candle for EVERY evaluation, including
    # "no signal", and one for each reason a signal was not taken. Observability only: it never changes an entry decision. The cap is per account and day; rows older than the keep days are deleted (at most 5000 a day).
    opportunity_ledger: bool = False
    opportunity_ledger_daily_cap: int = 1500
    opportunity_ledger_keep_days: int = 30
    # Repeat-failure limits (one mode switch for all three; a limit of 0 disables that limit whatever the mode).
    # Each counts live emergency exits caused by a protective stop that could not be established, by category:
    #   structural    the stop cannot be placed (unavailable, beyond liquidation, rejected by Binance). Repeats
    #                 identically, so: 2 per account AND pair per 24 h.
    #   transient     exchange/API trouble (timeouts, 5xx, rate limits). Not pair-specific, so: 3 per ACCOUNT (any
    #                 pair) per 6 h. A single exit already means three failed attempts in a row.
    #   unclassified  anything else, often an unmapped Binance rejection that is specific to one symbol, so: 3 per
    #                 account AND pair per 24 h.
    # When a limit is reached, new entries in its scope are blocked until the oldest counted exit leaves its window.
    protection_fail_limit_mode: str = "observe"
    protection_fail_limit: int = 2
    protection_fail_window_hours: float = 24.0
    protection_transient_limit: int = 3
    protection_transient_window_hours: float = 6.0
    protection_unclassified_limit: int = 3
    protection_unclassified_window_hours: float = 24.0
    # How often the same blocking reason may alert the customer again (in memory; one alert after a restart).
    protection_alert_repeat_hours: float = 6.0
    # Strategy guards (docs/safety/strategy_guards.md). off = the bot behaves exactly as before (the default); observe = every guard
    # computes and LOGS what it would have refused, nothing is blocked and nothing is written; enforce = a guard that fires blocks the
    # NEW entry (open positions are never touched). A threshold of 0 switches that one guard off. The operator kill switch is checked
    # first and stays authoritative: a guard can only ever add a refusal, never lift one. All numbers are provisional until tuned.
    strategy_guards_mode: str = "off"
    # The guard mode read ONLY by rsi_mr_v1 and donchian_breakout_v1 (audit H2/M1). They trade only in `enforce`; STRATEGY_GUARDS_MODE then affects only EMA.
    new_strategy_guards_mode: str = "off"
    # A paper RSI or Donchian entry is taken only if its signal candle closed at most this many minutes ago (audit M5). 1 to 59.
    new_strategy_entry_window_minutes: float = 10.0
    # EMA decides on CLOSED candles only (docs/safety/ema_closed_candle.md). Off = today's behaviour: the still-forming last candle feeds the signal.
    ema_closed_candle_only: bool = False
    # Account-wide daily loss limit in dollars, set by the customer (docs/safety/account_daily_loss.md), LIVE accounts only. False = off (default): nothing is enforced. True: no NEW entry for
    # the rest of the account's local day once its value (exchange balance plus open positions at mark) is the customer's amount below the day-start value; a live account with no amount
    # set takes no new entry (fail closed). Open trades keep their stops and exits. Replaces the old percent switch ACCOUNT_DAILY_LOSS_PCT, which nothing reads any more.
    account_daily_loss_limit: bool = False
    account_day_timezone: str = "Africa/Lagos"  # the day boundary (00:00 to 23:59 local); an invalid name blocks new live entries (fail closed)
    # Futures ceiling (docs/safety/account_daily_loss.md). 0 = off. Above 0: a new live Futures entry is refused when the Binance leverage on the pair is higher than this
    # or the margin mode is not isolated (or cannot be read). The bot only READS leverage and margin mode; it never sets either.
    futures_max_leverage: float = 0.0
    # strict (default): refuse an entry when the pair's Binance leverage is above FUTURES_MAX_LEVERAGE (above). size_cap: do not refuse; size the position to
    # min(Binance leverage, the account's max_leverage). Needs PROTECTION_PRECHECK_MODE=enforce, otherwise it behaves as strict. See docs/safety/customer_leverage.md.
    futures_leverage_mode: str = "strict"
    # Total loss stop (docs/safety/risk_per_trade.md), LIVE accounts only. False = off (default). True: new entries stop when an account's equity is 50 percent or more below its
    # reference equity (risk_limits.TOTAL_STOP_PCT, the same for every account), until the customer resets it on the dashboard. Open trades are never touched.
    account_total_loss_stop: bool = False
    # Small-capital pairs (docs/safety/small_capital_pairs.md): False = off (default), nothing changes. True: a pair whose minimum order the account's capital x leverage cap cannot meet is
    # recorded with a reason, shown to the customer with the capital needed, and left out of Auto Select.
    small_capital_pairs: bool = False
    # Demo runner (docs/safety/demo_runner.md): False = off (default), no demo endpoint is reachable and no account can resolve to DEMO. True: a customer who enters separate demo keys and
    # confirms can run the full live path against Binance Futures Demo Trading / Spot Testnet, labelled DEMO everywhere and kept apart from live and paper records.
    demo_runner: bool = False
    # Live RSI mean reversion (docs/safety/live_rsi.md): False = off (default), rsi_mr_v1 stays paper only. True: a LIVE (or DEMO) account that is opted in to rsi_mr_v1 (extra_strategies) may take an RSI entry when
    # RSI_MR_ENABLED is on and NEW_STRATEGY_GUARDS_MODE=enforce, with the same guards, sizing, protective stop and limits as an EMA entry. One live slot: EMA has priority, RSI only if EMA took no entry.
    live_rsi_mr: bool = False
    # Live Donchian breakout with a trailing stop (docs/safety/live_donchian.md): False = off (default), donchian_breakout_v1 stays paper only. True: an opted-in LIVE (or DEMO) account may take a Donchian
    # entry with the same guards and limits as EMA, and its protective stop is moved only in the favourable direction (new stop placed and verified first, old one cancelled after; a failed move keeps the old stop).
    live_donchian: bool = False
    # Live multi-position (docs/safety/live_multi_position.md): False = off (default), a live account holds one trade at a time as before. True: an account may hold up to its own `live_slots` (1 to 3) trades,
    # one per pair, priority Donchian then EMA then RSI, one new entry per cycle, with the open risk capped across the trades (LIVE_TOTAL_RISK_CAP_PCT and the daily dollar limit) and the capital shared.
    live_multi_position: bool = False
    # How many live trades an account may hold when its own `live_slots` is EMPTY (1 to 3, default 1). One bot-wide number for every account: an account's own setting still wins. Only read when LIVE_MULTI_POSITION is on.
    live_default_slots: int = 1
    # Reporting (docs/safety/reporting.md): False = off (default), the existing summaries and screens are unchanged. True: GET /api/reports/summary and the Performance report, and a daily Telegram summary that keeps
    # live, demo and practice apart and says "net" only when the real fees of every trade are known.
    reporting_v2: bool = False
    # Setup advisor (docs/safety/setup_advisor.md): False = off (default): no advice route, no notes, every screen and response as today. True: GET/POST /api/account/advice returns plain notes about the
    # account's settings, computed with the same rules the bot enforces. It only informs: it never changes a setting, blocks a save or changes how the bot trades.
    setup_advisor: bool = False
    live_total_risk_cap_pct: float = 3.0  # the most open risk, as a percent of the trading capital, across all open live trades once a second or third trade is added (0 = no percent cap)
    # Foreign-order alarm (docs/safety/foreign_orders.md): "off" (default) or "alert". Tells the customer when their Binance account holds an open order or position the bot did not open. Read-only: it
    # never cancels, closes or changes anything. At most one look per account every FOREIGN_ORDER_CHECK_MINUTES (5 to 240).
    foreign_order_alarm: str = "off"
    foreign_order_check_minutes: float = 15.0
    # With the switch on, an EMA entry is taken only if the signal candle closed at most this many minutes ago. 1 to 59.
    ema_entry_window_minutes: float = 10.0
    # Give-back alert (docs/safety/give_back_alarm.md): ONE owner alert per open live trade when it has given back this fraction of the profit at its best price, once the best price was at least
    # giveback_alert_min_peak_r x R. 0 = OFF (the default). Alert only: no order, no stop move, nothing else changes.
    giveback_alert_fraction: float = 0.0
    giveback_alert_min_peak_r: float = 1.0
    ema_min_gap_atr: float = 0.0  # EMA crossover: |fast - slow| must be at least this many ATRs when the entry is taken (0 = off)
    ema_stop_cooldown_hours: float = 0.0  # no new entry on a pair for this long after a trade on it was stopped out (0 = off)
    fee_guard_margin: float = 0.0  # expected move must be at least margin x (round-trip fees + slippage) (0 = off)
    fee_guard_fee_bps: float = 5.0  # taker fee per side, basis points (research assumption; the account's real tier is not read here)
    fee_guard_slippage_bps: float = 11.0  # round-trip slippage, basis points (research assumption: 3 on entry, 8 on a stop exit)
    fee_guard_expected_move_atr: float = 1.0  # expected gross move of a trade in ATRs (the strategy has no profit target: a proxy)
    # The profit lock (docs/safety/profit_lock.md): once a trade's best price has been profit_lock_r x R beyond the entry (R = distance from the entry to the initial stop), its stop moves to the entry plus the
    # round-trip cost buffer. 0 = OFF (the default). profit_lock_every_round False (the default) judges it on CLOSED candles, the mode the sealed test simulated; True judges it every round (5 minutes) from the running
    # best price, which was NOT simulated, with a minimum improvement and a minimum interval per stop move to bound the exchange calls.
    profit_lock_r: float = 0.0
    profit_lock_every_round: bool = False
    profit_move_min_interval_seconds: int = 900
    profit_move_min_improve_atr: float = 0.25
    # The take-profit layer (docs/safety/take_profit_management.md). off (the default) | observe | paper | live. Anything else is off. take_profit_live_enabled is the separate owner switch for LIVE accounts and is false by default.
    take_profit_mode: str = "off"
    take_profit_live_enabled: bool = False
    take_profit_preset: str = "example_five_step"  # the global default for an account with no config of its own (untuned example)
    take_profit_trail_atr: float = 2.0
    take_profit_trail_floor_r: float = 0.5
    max_open_positions: int = 1  # open positions per account (0 = no cap in the guards). Also the multi-trade setting: PAPER accounts only, clamped to 1..3 (multi_trade.py)
    max_total_risk_pct: float = 2.0  # sum of the risk % of open positions plus the new one (0 = no cap)
    strategy_daily_loss_pct: float = 0.0  # stop NEW entries for the rest of the UTC day once the day's net loss reaches this % of capital (0 = off)
    strategy_pause_after_losses: int = 0  # pause the strategy for the account after this many consecutive net losses (0 = off)
    strategy_streak_pause_hours: float = 24.0  # a loss-streak pause lasts this long (0 = until the owner releases it)
    strategy_expectancy_window: int = 20  # pause, until the owner releases it, if net expectancy over this many trades is negative (0 = off)
    # Multi-trade market grade (multi_trade.py). STARTING VALUES, not tuned on any data. Only used by PAPER accounts with MAX_OPEN_POSITIONS > 1.
    grade2_min_trades: int = 10  # closed trades judged for grade 2 (fewer = grade 1)
    grade3_min_trades: int = 20  # closed trades judged for grade 3
    grade_extreme_atr: float = 3.0  # ATR% above this many times its rolling average = extreme volatility = grade 1
    grade_daily_loss_fraction: float = 0.5  # grade 3 needs today's loss under this fraction of STRATEGY_DAILY_LOSS_PCT
    paper_min_notional: float = 10.0  # paper multi-trade: skip a 2nd or 3rd entry whose notional is below this (stand-in for the exchange minimum)
    # rsi_mr_v1 (rsi_mr.py). OFF by default and PAPER ONLY IN CODE: a live account never runs it, whatever RSI_MR_PAPER_ONLY says (that
    # setting exists so the intent is visible in the environment file; setting it false changes nothing).
    rsi_mr_enabled: bool = False
    rsi_mr_paper_only: bool = True
    rsi_mr_timeframe: str = "1h"
    rsi_mr_risk_pct: float = 0.5  # risk per RSI trade, % of balance; the smaller of this and the account's own risk % is used (EMA default is 1.0)
    rsi_mr_adx_max: float = 25.0
    rsi_mr_stop_atr: float = 1.5
    rsi_mr_target_atr: float = 1.0
    rsi_mr_time_stop_candles: int = 24
    rsi_mr_pause_after_losses: int = 2  # consecutive net losses on the SAME pair that pause rsi_mr_v1 on that pair (0 = off)
    rsi_mr_spot_fee_bps: float = 10.0  # taker fee per side on Spot, basis points
    rsi_mr_futures_fee_bps: float = 5.0  # taker fee per side on Futures, basis points
    rsi_mr_slippage_bps: float = 5.0  # slippage per side, basis points
    # donchian_breakout_v1 (donchian.py). OFF by default and PAPER ONLY IN CODE, exactly like rsi_mr_v1: a live account never runs it, whatever
    # DONCHIAN_PAPER_ONLY says (that setting only makes the intent visible in the environment file).
    donchian_enabled: bool = False
    donchian_paper_only: bool = True
    donchian_timeframe: str = "1h"
    donchian_risk_pct: float = 0.5  # risk per Donchian trade, % of balance; the smaller of this and the account's own risk % is used
    donchian_entry_period: int = 20
    donchian_exit_period: int = 10
    donchian_volume_mult: float = 1.5
    donchian_atr_extreme_mult: float = 3.0
    donchian_stop_atr: float = 1.5
    donchian_trail_atr: float = 2.0
    donchian_stop_cooldown_hours: float = 4.0  # no new Donchian entry on a pair for this long after its stop loss was hit (0 = off)
    donchian_spot_fee_bps: float = 10.0
    donchian_futures_fee_bps: float = 5.0
    donchian_slippage_bps: float = 5.0  # per side
    owner_alert_chat_id: str | None = None  # Telegram chat for owner alerts from the strategy guards (falls back to BILLING_ALERT_CHAT_ID)
    # Wording of profit figures ("before fees", "simulated"); OFF = every message and screen exactly as before. See pnl_labels.py.
    pnl_labels: bool = False
    # Subscription billing, Stage 0 (billing/entitlement.py). OFF = is_entitled() is exactly Customer.has_paid and nothing else changes.
    # Admin dashboard (docs/security/admin_dashboard.md): False = off (default), the admin routes are not mounted (404). ADMIN_EMAILS is the only list of admins (never a database column).
    admin_dashboard_enabled: bool = False
    admin_emails: tuple = ()
    # Registration of NEW customers: "open" (default) or "closed" (a new signup is refused with a plain message; login, activation of existing customers and the admin dashboard are unaffected).
    signups_mode: str = "open"
    # Admin actions (docs/safety/operator_settings.md): False = off (default). The admin dashboard stays read-only: every write route (settings, pause, suspend, extend, notes, kill flag) answers 403 until this is on.
    admin_actions_enabled: bool = False
    # Account closure (docs/safety/statements_and_closure.md): False = off (default). True: an admin can COMPLETE an approved deletion request from the dashboard (erases the customer's personal data).
    account_deletion_enabled: bool = False
    # Email (docs/safety/email_and_recovery.md): `off` (default) = nothing is sent and the recovery screens say email is not set up. `smtp` or `http` need their credentials below, entered by the owner in the
    # environment (never in the database, never in the repository).
    email_transport: str = "off"
    email_from: str = ""
    email_smtp_host: str = ""
    email_smtp_port: int = 587
    email_smtp_user: str = ""
    email_smtp_password: str | None = field(default=None, repr=False)
    email_smtp_security: str = "starttls"  # starttls | ssl | none
    email_http_url: str = ""
    email_http_key: str | None = field(default=None, repr=False)
    email_reset_ttl_minutes: int = 30
    email_verify_ttl_hours: int = 48
    # Strategy availability (docs/safety/strategy_availability.md), all off or EMA-only by default. Which of the extra strategies a customer may CHOOSE, what a NEW account starts with, and whether customers can choose at
    # all. None of these switches a strategy on for trading: the live switches (LIVE_RSI_MR, LIVE_DONCHIAN) stay where they are.
    # Which strategies the WHOLE BOT may trade, the same for every account (docs/safety/bot_wide_features.md). `ema` (EMA only) by default; `ema,donchian,rsi` allows all three. There is no per-account opt-in.
    enabled_strategies: str = "ema"
    # Customer status line (docs/safety/health_and_status.md): False = off (default), GET /api/account/status-line answers 404.
    status_line: bool = False
    subscription_billing_enabled: bool = False
    # Hourly recovery of a Paystack renewal whose webhook never arrived (docs/security/billing_paystack_subscriptions.md). OFF by default: it makes read-only calls with the live Paystack key, and the operator
    # enables anything that uses a secret key by hand. Read only while SUBSCRIPTION_BILLING_ENABLED is on.
    paystack_renewal_reconcile: bool = False
    # Days a subscription stays entitled after its paid period ends (owner decision D2: 5). Malformed or negative counts as the default or 0.
    subscription_grace_days: int = 5
    # Stage 1 (Paystack subscriptions). Read only while SUBSCRIPTION_BILLING_ENABLED is on. The plan is created by the
    # owner in the Paystack dashboard (NGN, monthly); its code and its price in kobo are configuration, never a default
    # that could charge anyone. 1,500,000 kobo = NGN 15,000.00 (owner decision, 10 Nov).
    paystack_plan_code: str | None = None
    paystack_plan_amount: int = 1_500_000
    # Telegram chat that receives billing alerts for the owner (failed renewals, unexplained amounts, refunds). Unset = log only.
    billing_alert_chat_id: str | None = None
    # Stage 2 (NOWPayments, USDT on BSC). Every one of these is read only while SUBSCRIPTION_BILLING_ENABLED is on, and the crypto
    # routes also need NOWPAYMENTS_ENABLED. Default OFF. The API key and the IPN secret are entered by the owner in the server .env
    # himself; they are never in git, logs, messages or chat. See docs/security/billing_nowpayments.md.
    nowpayments_enabled: bool = False
    nowpayments_ipn_mode: str = "off"  # off | observe | enforce (anything unrecognised is off)
    nowpayments_api_key: str | None = field(default=None, repr=False)
    nowpayments_ipn_secret: str | None = field(default=None, repr=False)
    nowpayments_pay_currency: str | None = None  # the code found by the probe, for example usdtbsc. Unset = the routes answer 503
    nowpayments_price_usd: str = "10"  # a decimal string; "" means NOWPAYMENTS_PRICE_USD was set to something malformed, zero or negative (checkout then refuses)
    nowpayments_underpay_tolerance_pct: float = 1.0  # owner decision D8
    nowpayments_ipn_url: str | None = None  # the public URL of POST /api/billing/nowpayments/ipn, sent with each invoice
    # --- Security hardening (docs/security/). Every switch is OFF / unset by default:
    # with all of them off the application behaves exactly as before they existed.
    # F-01: verify each Paystack charge with Paystack's API, match the reference issued at
    # /initialize, check amount and currency, and record processed events (unique constraint).
    # PAYSTACK_STRICT_VERIFY: "off" (unset, 0, false: today's behaviour), "log" (run the full verification and log the
    # verdict, but accept and reject exactly as today), "enforce" ("1", true, yes, on, enforce: the verdict decides).
    paystack_verify_mode: str = "off"
    # F-03: take the single-instance lock inside the API lifespan too (not only in main.py).
    api_single_instance_lock: bool = False
    # F-05: when set, the Telegram webhook requires this value in the
    # X-Telegram-Bot-Api-Secret-Token header. Unset = accept every request (today's behaviour).
    telegram_webhook_secret: str | None = field(default=None, repr=False)
    # F-04: in-app rate limit and login throttle (the Nginx limits are separate; see docs/security).
    rate_limit_enabled: bool = False
    rate_limit_per_minute: int = 120
    rate_limit_auth_per_minute: int = 10
    login_throttle_enabled: bool = False
    login_max_failures: int = 5
    login_lockout_seconds: int = 900
    # Browser guards (docs/security/browser_guards.md), both False = off (default): refuse an unsafe request that comes from another site, and add the standard security headers to answers.
    csrf_origin_check: bool = False
    security_headers: bool = False
    # F-06: switch off /docs, /redoc and /openapi.json.
    disable_api_docs: bool = False
    # WAL + busy timeout for SQLite. PREPARED ONLY: do not enable without the runbook.
    sqlite_wal: bool = False
    sqlite_busy_timeout_ms: int = 15000
    # Observation only (docs/safety/lock_watch.md): one warning line when a write transaction stays open longer than this many seconds. 0 = off.
    lock_watch_seconds: float = 3.0
    # Operator kill switch (docs/safety/kill_switch.md). The switch itself defaults to RELEASED, so shipping this
    # changes nothing until the owner engages it. The break-glass file, if it exists, also engages it.
    kill_switch_file: str = "./KILL_SWITCH"
    # A failed read (locked database, filesystem error) is retried for this long before the fail-closed rule applies.
    kill_switch_read_retry_seconds: float = 3.0
    kill_switch_read_retry_interval_seconds: float = 0.5

    @property
    def paystack_strict_verify(self) -> bool:
        """True only in enforce mode (kept for callers that ask a yes/no question)."""
        return self.paystack_verify_mode == "enforce"


LEGACY_FUTURES_TESTNET_VARS = ("TESTNET_FUTURES_API_KEY", "TESTNET_FUTURES_API_SECRET")


def warn_about_legacy_futures_testnet_env(logger) -> bool:
    """Log (never the values) that the legacy Futures Testnet variables are
    set but ignored. They must never authenticate anything: that registry is
    not Binance Demo Trading and ccxt no longer supports the old host."""
    present = [name for name in LEGACY_FUTURES_TESTNET_VARS if os.environ.get(name)]
    if present:
        logger.warning(
            "%s is set but IGNORED: the Binance Futures Testnet is no longer supported. Futures paper trading uses "
            "Binance Demo Trading keys in DEMO_FUTURES_API_KEY / DEMO_FUTURES_API_SECRET.",
            ", ".join(present),
        )
    return bool(present)


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "sqlite:///./mba_bot.db"),
        encryption_key=os.environ.get("ENCRYPTION_KEY"),
        poll_interval_seconds=_env_int("POLL_INTERVAL_SECONDS", 300),
        timeframe=os.environ.get("TIMEFRAME", "1h"),
        ohlcv_limit=_env_int("OHLCV_LIMIT", 200),
        trial_days=_env_int("TRIAL_DAYS", 7),
        ema_fast_period=_env_int("EMA_FAST_PERIOD", 20),
        ema_slow_period=_env_int("EMA_SLOW_PERIOD", 50),
        atr_period=_env_int("ATR_PERIOD", 14),
        atr_stop_multiplier=_env_float("ATR_STOP_MULTIPLIER", 2.0),
        atr_flat_threshold=_env_float("ATR_FLAT_THRESHOLD", 0.75),
        atr_rolling_window=_env_int("ATR_ROLLING_WINDOW", 50),
        risk_pct_default=_env_float("RISK_PCT_DEFAULT", 1.0),
        risk_pct_max=risk_limits_module.clamp_limit(_env_float("RISK_PCT_MAX", 2.0)),
        max_notional_multiplier=_env_float("MAX_NOTIONAL_MULTIPLIER", 3.0),
        # TESTNET_API_KEY/SECRET are the legacy, pre-split var names -
        # kept as a fallback for the spot pair only, so an existing
        # deployment's working spot paper trading doesn't go dark the
        # moment this ships. Futures has NO fallback of any kind: it uses
        # only DEMO_FUTURES_API_KEY/SECRET, and fails safe (no usable
        # credentials, no client built) until they are set. The old
        # TESTNET_FUTURES_* variables are deliberately never read.
        testnet_spot_api_key=os.environ.get("TESTNET_SPOT_API_KEY") or os.environ.get("TESTNET_API_KEY"),
        testnet_spot_api_secret=os.environ.get("TESTNET_SPOT_API_SECRET") or os.environ.get("TESTNET_API_SECRET"),
        demo_futures_api_key=os.environ.get("DEMO_FUTURES_API_KEY"),
        demo_futures_api_secret=os.environ.get("DEMO_FUTURES_API_SECRET"),
        paper_starting_balance=_env_float("PAPER_STARTING_BALANCE", 10_000.0),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN"),
        telegram_bot_username=os.environ.get("TELEGRAM_BOT_USERNAME"),
        whatsapp_provider_token=os.environ.get("WHATSAPP_PROVIDER_TOKEN"),
        jwt_secret=os.environ.get("JWT_SECRET"),
        jwt_algorithm=os.environ.get("JWT_ALGORITHM", "HS256"),
        jwt_expires_minutes=_env_int("JWT_EXPIRES_MINUTES", 60 * 24 * 7),
        frontend_origin=os.environ.get("FRONTEND_ORIGIN", "http://localhost:5173"),
        cookie_secure=_env_bool("COOKIE_SECURE", True),
        paystack_secret_key=os.environ.get("PAYSTACK_SECRET_KEY"),
        paystack_amount=_env_int("PAYSTACK_AMOUNT", 0),
        paystack_currency=os.environ.get("PAYSTACK_CURRENCY", "NGN"),
        protection_max_attempts=_env_int("PROTECTION_MAX_ATTEMPTS", 3),
        protection_retry_delay_seconds=_env_float("PROTECTION_RETRY_DELAY_SECONDS", 2.0),
        entry_resolve_attempts=_env_int("ENTRY_RESOLVE_ATTEMPTS", 5),
        entry_resolve_delay_seconds=_env_float("ENTRY_RESOLVE_DELAY_SECONDS", 1.0),
        entry_unknown_void_after_seconds=_env_int("ENTRY_UNKNOWN_VOID_AFTER_SECONDS", 180),
        spot_stop_limit_buffer_pct=_env_float("SPOT_STOP_LIMIT_BUFFER_PCT", 0.5),
        protection_software_grace_pct=_env_float("PROTECTION_SOFTWARE_GRACE_PCT", 0.5),
        recovery_interval_seconds=_env_int("RECOVERY_INTERVAL_SECONDS", 15),
        stop_limit_monitor_interval_seconds=_env_int("STOP_LIMIT_MONITOR_INTERVAL_SECONDS", 15),
        lock_file=os.environ.get("MBA_BOT_LOCK_FILE", "./mba_bot.lock"),
        max_concurrent_cycles=max(1, _env_int("MAX_CONCURRENT_CYCLES", 6)),
        cycle_watchdog_seconds=max(1, _env_int("CYCLE_WATCHDOG_SECONDS", 120)),
        futures_pair_expansion=_env_bool("FUTURES_PAIR_EXPANSION", False),
        paystack_verify_mode=parse_verify_mode(os.environ.get("PAYSTACK_STRICT_VERIFY")),
        api_single_instance_lock=_env_bool("API_SINGLE_INSTANCE_LOCK", False),
        telegram_webhook_secret=os.environ.get("TELEGRAM_WEBHOOK_SECRET") or None,
        rate_limit_enabled=_env_bool("RATE_LIMIT_ENABLED", False),
        rate_limit_per_minute=max(1, _env_int("RATE_LIMIT_PER_MINUTE", 120)),
        rate_limit_auth_per_minute=max(1, _env_int("RATE_LIMIT_AUTH_PER_MINUTE", 10)),
        login_throttle_enabled=_env_bool("LOGIN_THROTTLE_ENABLED", False),
        login_max_failures=max(1, _env_int("LOGIN_MAX_FAILURES", 5)),
        login_lockout_seconds=max(1, _env_int("LOGIN_LOCKOUT_SECONDS", 900)),
        csrf_origin_check=_env_bool("CSRF_ORIGIN_CHECK", False),
        security_headers=_env_bool("SECURITY_HEADERS", False),
        disable_api_docs=_env_bool("DISABLE_API_DOCS", False),
        sqlite_wal=_env_bool("SQLITE_WAL", False),
        sqlite_busy_timeout_ms=max(1000, _env_int("SQLITE_BUSY_TIMEOUT_MS", 15000)),
        lock_watch_seconds=_lock_watch_seconds(os.environ.get("LOCK_WATCH_SECONDS")),
        kill_switch_file=os.environ.get("KILL_SWITCH_FILE")
        or os.path.join(os.path.dirname(os.path.abspath(os.environ.get("MBA_BOT_LOCK_FILE", "./mba_bot.lock"))), "KILL_SWITCH"),
        kill_switch_read_retry_seconds=min(30.0, max(0.0, _env_float("KILL_SWITCH_READ_RETRY_SECONDS", 3.0))),
        kill_switch_read_retry_interval_seconds=min(5.0, max(0.05, _env_float("KILL_SWITCH_READ_RETRY_INTERVAL_SECONDS", 0.5))),
        trade_telemetry=_env_bool("TRADE_TELEMETRY", False),
        protection_precheck_mode=parse_guard_mode(os.environ.get("PROTECTION_PRECHECK_MODE")),
        precheck_min_maint_rate=min(0.2, max(0.0, _env_float("PRECHECK_MIN_MAINT_RATE", 0.005))),
        precheck_stop_safety_fraction=min(1.0, max(0.1, _env_float("PRECHECK_STOP_SAFETY_FRACTION", 0.75))),
        precheck_cross_collateral_factor=min(1.0, max(0.1, _env_float("PRECHECK_CROSS_COLLATERAL_FACTOR", 0.9))),
        protection_fail_limit_mode=parse_guard_mode(os.environ.get("PROTECTION_FAIL_LIMIT_MODE")),
        protection_fail_limit=max(0, _env_int("PROTECTION_FAIL_LIMIT", 2)),
        protection_fail_window_hours=max(0.1, _env_float("PROTECTION_FAIL_WINDOW_HOURS", 24.0)),
        protection_alert_repeat_hours=max(0.1, _env_float("PROTECTION_ALERT_REPEAT_HOURS", 6.0)),
        strategy_guards_mode=parse_strategy_guards_mode(os.environ.get("STRATEGY_GUARDS_MODE")),
        new_strategy_guards_mode=parse_strategy_guards_mode(os.environ.get("NEW_STRATEGY_GUARDS_MODE")),
        new_strategy_entry_window_minutes=min(59.0, max(1.0, _env_float("NEW_STRATEGY_ENTRY_WINDOW_MINUTES", 10.0))),
        ema_closed_candle_only=_env_bool("EMA_CLOSED_CANDLE_ONLY", False),
        account_daily_loss_limit=_env_bool("ACCOUNT_DAILY_LOSS_LIMIT", False),
        account_day_timezone=(os.environ.get("ACCOUNT_DAY_TIMEZONE") or "Africa/Lagos").strip() or "Africa/Lagos",
        futures_max_leverage=min(125.0, max(0.0, _env_float("FUTURES_MAX_LEVERAGE", 0.0))),
        futures_leverage_mode=leverage_module.parse_mode(os.environ.get("FUTURES_LEVERAGE_MODE")),
        account_total_loss_stop=_env_bool("ACCOUNT_TOTAL_LOSS_STOP", False),
        small_capital_pairs=_env_bool("SMALL_CAPITAL_PAIRS", False),
        demo_runner=_env_bool("DEMO_RUNNER", False),
        live_rsi_mr=_env_bool("LIVE_RSI_MR", False),
        live_donchian=_env_bool("LIVE_DONCHIAN", False),
        live_multi_position=_env_bool("LIVE_MULTI_POSITION", False),
        live_default_slots=_live_default_slots_from_env(),
        reporting_v2=_env_bool("REPORTING_V2", False),
        setup_advisor=_env_bool("SETUP_ADVISOR", False),
        live_total_risk_cap_pct=min(100.0, max(0.0, _env_float("LIVE_TOTAL_RISK_CAP_PCT", 3.0))),
        foreign_order_alarm=foreign_orders_module.parse_mode(os.environ.get("FOREIGN_ORDER_ALARM")),
        foreign_order_check_minutes=min(240.0, max(5.0, _env_float("FOREIGN_ORDER_CHECK_MINUTES", 15.0))),
        ema_entry_window_minutes=min(59.0, max(1.0, _env_float("EMA_ENTRY_WINDOW_MINUTES", 10.0))),
        giveback_alert_fraction=_fraction_from_env("GIVEBACK_ALERT_FRACTION"),
        giveback_alert_min_peak_r=_r_multiple_from_env("GIVEBACK_ALERT_MIN_PEAK_R") or 1.0,
        ema_min_gap_atr=min(5.0, max(0.0, _env_float("EMA_MIN_GAP_ATR", 0.0))),
        ema_stop_cooldown_hours=min(720.0, max(0.0, _env_float("EMA_STOP_COOLDOWN_HOURS", 0.0))),
        fee_guard_margin=min(100.0, max(0.0, _env_float("FEE_GUARD_MARGIN", 0.0))),
        fee_guard_fee_bps=min(100.0, max(0.0, _env_float("FEE_GUARD_FEE_BPS", 5.0))),
        fee_guard_slippage_bps=min(500.0, max(0.0, _env_float("FEE_GUARD_SLIPPAGE_BPS", 11.0))),
        fee_guard_expected_move_atr=min(20.0, max(0.0, _env_float("FEE_GUARD_EXPECTED_MOVE_ATR", 1.0))),
        profit_lock_r=_lock_r_from_env("PROFIT_LOCK_R"),
        profit_lock_every_round=_env_bool("PROFIT_LOCK_EVERY_ROUND", False),
        profit_move_min_interval_seconds=min(86_400, max(60, _env_int("PROFIT_MOVE_MIN_INTERVAL_SECONDS", 900))),
        profit_move_min_improve_atr=min(5.0, max(0.01, _env_float("PROFIT_MOVE_MIN_IMPROVE_ATR", 0.25))),
        take_profit_mode=(os.environ.get("TAKE_PROFIT_MODE") or "off").strip().lower() if (os.environ.get("TAKE_PROFIT_MODE") or "off").strip().lower() in ("off", "observe", "paper", "live") else "off",
        take_profit_live_enabled=_env_bool("TAKE_PROFIT_LIVE_ENABLED", False),
        take_profit_preset=(os.environ.get("TAKE_PROFIT_PRESET") or "example_five_step").strip(),
        take_profit_trail_atr=min(20.0, max(0.5, _env_float("TAKE_PROFIT_TRAIL_ATR", 2.0))),
        take_profit_trail_floor_r=min(10.0, max(0.0, _env_float("TAKE_PROFIT_TRAIL_FLOOR_R", 0.5))),
        max_open_positions=min(50, max(0, _env_int("MAX_OPEN_POSITIONS", 1))),
        max_total_risk_pct=min(100.0, max(0.0, _env_float("MAX_TOTAL_RISK_PCT", 2.0))),
        strategy_daily_loss_pct=min(100.0, max(0.0, _env_float("STRATEGY_DAILY_LOSS_PCT", 0.0))),
        strategy_pause_after_losses=min(100, max(0, _env_int("STRATEGY_PAUSE_AFTER_LOSSES", 0))),
        strategy_streak_pause_hours=min(8760.0, max(0.0, _env_float("STRATEGY_STREAK_PAUSE_HOURS", 24.0))),
        strategy_expectancy_window=min(1000, max(0, _env_int("STRATEGY_EXPECTANCY_WINDOW", 20))),
        grade2_min_trades=min(200, max(1, _env_int("GRADE2_MIN_TRADES", 10))),
        grade3_min_trades=min(500, max(1, _env_int("GRADE3_MIN_TRADES", 20))),
        grade_extreme_atr=min(20.0, max(1.0, _env_float("GRADE_EXTREME_ATR", 3.0))),
        grade_daily_loss_fraction=min(1.0, max(0.0, _env_float("GRADE_DAILY_LOSS_FRACTION", 0.5))),
        paper_min_notional=min(100_000.0, max(0.0, _env_float("PAPER_MIN_NOTIONAL", 10.0))),
        rsi_mr_enabled=_env_bool("RSI_MR_ENABLED", False),
        rsi_mr_paper_only=_env_bool("RSI_MR_PAPER_ONLY", True),
        rsi_mr_timeframe=parse_strategy_timeframe("RSI_MR_TIMEFRAME", os.environ.get("RSI_MR_TIMEFRAME")),
        rsi_mr_risk_pct=min(2.0, max(0.0, _env_float("RSI_MR_RISK_PCT", 0.5))),
        rsi_mr_adx_max=min(100.0, max(1.0, _env_float("RSI_MR_ADX_MAX", 25.0))),
        rsi_mr_stop_atr=min(10.0, max(0.5, _env_float("RSI_MR_STOP_ATR", 1.5))),
        rsi_mr_target_atr=min(10.0, max(0.1, _env_float("RSI_MR_TARGET_ATR", 1.0))),
        rsi_mr_time_stop_candles=min(500, max(1, _env_int("RSI_MR_TIME_STOP_CANDLES", 24))),
        rsi_mr_pause_after_losses=min(100, max(0, _env_int("RSI_MR_PAUSE_AFTER_LOSSES", 2))),
        rsi_mr_spot_fee_bps=min(100.0, max(0.0, _env_float("RSI_MR_SPOT_FEE_BPS", 10.0))),
        rsi_mr_futures_fee_bps=min(100.0, max(0.0, _env_float("RSI_MR_FUTURES_FEE_BPS", 5.0))),
        rsi_mr_slippage_bps=min(250.0, max(0.0, _env_float("RSI_MR_SLIPPAGE_BPS", 5.0))),
        donchian_enabled=_env_bool("DONCHIAN_ENABLED", False),
        donchian_paper_only=_env_bool("DONCHIAN_PAPER_ONLY", True),
        donchian_timeframe=parse_strategy_timeframe("DONCHIAN_TIMEFRAME", os.environ.get("DONCHIAN_TIMEFRAME")),
        donchian_risk_pct=min(2.0, max(0.0, _env_float("DONCHIAN_RISK_PCT", 0.5))),
        donchian_entry_period=min(500, max(2, _env_int("DONCHIAN_ENTRY_PERIOD", 20))),
        donchian_exit_period=min(500, max(2, _env_int("DONCHIAN_EXIT_PERIOD", 10))),
        donchian_volume_mult=min(20.0, max(0.0, _env_float("DONCHIAN_VOLUME_MULT", 1.5))),
        donchian_atr_extreme_mult=min(50.0, max(1.0, _env_float("DONCHIAN_ATR_EXTREME_MULT", 3.0))),
        donchian_stop_atr=min(10.0, max(0.5, _env_float("DONCHIAN_STOP_ATR", 1.5))),
        donchian_trail_atr=min(20.0, max(0.5, _env_float("DONCHIAN_TRAIL_ATR", 2.0))),
        donchian_stop_cooldown_hours=min(720.0, max(0.0, _env_float("DONCHIAN_STOP_COOLDOWN_HOURS", 4.0))),
        donchian_spot_fee_bps=min(100.0, max(0.0, _env_float("DONCHIAN_SPOT_FEE_BPS", 10.0))),
        donchian_futures_fee_bps=min(100.0, max(0.0, _env_float("DONCHIAN_FUTURES_FEE_BPS", 5.0))),
        donchian_slippage_bps=min(250.0, max(0.0, _env_float("DONCHIAN_SLIPPAGE_BPS", 5.0))),
        owner_alert_chat_id=(os.environ.get("OWNER_ALERT_CHAT_ID") or os.environ.get("BILLING_ALERT_CHAT_ID") or None),
        pnl_labels=_env_bool("PNL_LABELS", False),
        admin_dashboard_enabled=_env_bool("ADMIN_DASHBOARD_ENABLED", False),
        admin_emails=tuple(sorted({e.strip().lower() for e in (os.environ.get("ADMIN_EMAILS") or "").split(",") if e.strip()})),
        signups_mode=parse_signups_mode(os.environ.get("SIGNUPS_MODE")),
        admin_actions_enabled=_env_bool("ADMIN_ACTIONS_ENABLED", False),
        account_deletion_enabled=_env_bool("ACCOUNT_DELETION_ENABLED", False),
        email_transport=parse_email_transport(os.environ.get("EMAIL_TRANSPORT")),
        email_from=(os.environ.get("EMAIL_FROM") or "").strip(),
        email_smtp_host=(os.environ.get("EMAIL_SMTP_HOST") or "").strip(),
        email_smtp_port=min(65535, max(1, _env_int("EMAIL_SMTP_PORT", 587))),
        email_smtp_user=(os.environ.get("EMAIL_SMTP_USER") or "").strip(),
        email_smtp_password=os.environ.get("EMAIL_SMTP_PASSWORD") or None,
        email_smtp_security=parse_smtp_security(os.environ.get("EMAIL_SMTP_SECURITY")),
        email_http_url=(os.environ.get("EMAIL_HTTP_URL") or "").strip(),
        email_http_key=os.environ.get("EMAIL_HTTP_KEY") or None,
        email_reset_ttl_minutes=min(120, max(5, _env_int("EMAIL_RESET_TTL_MINUTES", 30))),
        email_verify_ttl_hours=min(168, max(1, _env_int("EMAIL_VERIFY_TTL_HOURS", 48))),
        enabled_strategies=parse_enabled_strategies(os.environ.get("ENABLED_STRATEGIES")),
        status_line=_env_bool("STATUS_LINE", False),
        subscription_billing_enabled=_env_bool("SUBSCRIPTION_BILLING_ENABLED", False),
        paystack_renewal_reconcile=_env_bool("PAYSTACK_RENEWAL_RECONCILE", False),
        subscription_grace_days=_grace_days_from_env(),
        paystack_plan_code=os.environ.get("PAYSTACK_PLAN_CODE") or None,
        paystack_plan_amount=max(0, _env_int("PAYSTACK_PLAN_AMOUNT", 1_500_000)),
        billing_alert_chat_id=os.environ.get("BILLING_ALERT_CHAT_ID") or None,
        nowpayments_enabled=_env_bool("NOWPAYMENTS_ENABLED", False),
        nowpayments_ipn_mode=parse_ipn_mode(os.environ.get("NOWPAYMENTS_IPN_MODE")),
        nowpayments_api_key=os.environ.get("NOWPAYMENTS_API_KEY") or None,
        nowpayments_ipn_secret=os.environ.get("NOWPAYMENTS_IPN_SECRET") or None,
        nowpayments_pay_currency=(os.environ.get("NOWPAYMENTS_PAY_CURRENCY") or "").strip().lower() or None,
        nowpayments_price_usd=_price_from_env(os.environ.get("NOWPAYMENTS_PRICE_USD")),
        nowpayments_underpay_tolerance_pct=_tolerance_from_env(os.environ.get("NOWPAYMENTS_UNDERPAY_TOLERANCE_PCT")),
        nowpayments_ipn_url=os.environ.get("NOWPAYMENTS_IPN_URL") or None,
        precheck_max_leverage=min(1000.0, max(1.0, _env_float("PRECHECK_MAX_LEVERAGE", 125.0))),
        precheck_tiers_cache_max_age_seconds=min(86400.0, max(0.0, _env_float("PRECHECK_TIERS_CACHE_MAX_AGE_SECONDS", 21600.0))),
        opportunity_ledger=_env_bool("OPPORTUNITY_LEDGER", False),
        opportunity_ledger_daily_cap=min(20000, max(10, _env_int("OPPORTUNITY_LEDGER_DAILY_CAP", 1500))),
        opportunity_ledger_keep_days=min(365, max(1, _env_int("OPPORTUNITY_LEDGER_KEEP_DAYS", 30))),
        protection_transient_limit=max(0, _env_int("PROTECTION_TRANSIENT_LIMIT", 3)),
        protection_transient_window_hours=max(0.1, _env_float("PROTECTION_TRANSIENT_WINDOW_HOURS", 6.0)),
        protection_unclassified_limit=max(0, _env_int("PROTECTION_UNCLASSIFIED_LIMIT", 3)),
        protection_unclassified_window_hours=max(0.1, _env_float("PROTECTION_UNCLASSIFIED_WINDOW_HOURS", 24.0)),
    )
