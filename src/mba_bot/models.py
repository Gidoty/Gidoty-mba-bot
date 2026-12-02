"""SQLAlchemy ORM models for the multi-tenant schema.

One Customer -> one TradingAccount -> one ApiCredential, many Trades.
Kept to a single account per customer for now, matching the "set it up
once at signup" onboarding flow described in the product spec; nothing
here blocks adding multiple accounts per customer later since the FK
lives on TradingAccount, not the other way round.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Lifetime access, unlocked one of two ways: the Paystack webhook
    # (apply_payment_event) on a real payment, or the operator running
    # `scripts/mark_customer_paid.py` for anyone who paid outside
    # Paystack (bank transfer, cash, ...) - both just set this flag the
    # same way. A new account is locked by default: there's no free
    # trial here, by the operator's choice - see db.list_active_accounts,
    # which the scheduler uses and which requires `has_paid` before it
    # will trade an account at all, paper or live.
    has_paid: Mapped[bool] = mapped_column(Boolean, default=False)
    # The Paystack transaction reference, or a free-text note (e.g. a
    # bank transfer reference) when unlocked manually.
    paystack_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)

    account: Mapped["TradingAccount"] = relationship(back_populates="customer", uselist=False, cascade="all, delete-orphan")
    # Subscription billing (billing/entitlement.py). Absent for every existing customer; read only when SUBSCRIPTION_BILLING_ENABLED is on.
    subscription: Mapped["Subscription | None"] = relationship(back_populates="customer", uselist=False, cascade="all, delete-orphan")


class TradingAccount(Base):
    __tablename__ = "trading_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), nullable=False, unique=True)

    # Short support-facing code ("MBA-7F3K9Q"), always set by application
    # code at creation time (see botcode.py) - nullable at the DB level
    # only because SQLite can't cheaply add a NOT NULL column to a table
    # that may already have rows (see the migration that introduced it).
    bot_code: Mapped[str | None] = mapped_column(String(20), nullable=True, unique=True)

    pair: Mapped[str] = mapped_column(String(20), nullable=False)
    market_type: Mapped[str] = mapped_column(String(10), nullable=False)
    # "manual" (default, preserves original single-configured-pair
    # behavior exactly) | "auto" (trader.py may reassign `pair` itself,
    # between trades only - see trader.py's open-trade guard around
    # auto-selection, a scheduler-side check independent of the
    # API-layer one in api/routers/account.py).
    pair_selection_mode: Mapped[str] = mapped_column(String(10), nullable=False, default="manual", server_default="manual")
    # Extra pairs for a multi-trade PAPER test account (comma separated, e.g. "ETH/USDT,BNB/USDT"), set by the owner directly in the
    # database; no API or screen writes it. Used only when MAX_OPEN_POSITIONS is above 1 and the account is in paper mode.
    # NULL or empty = the single `pair`, exactly as before. Read it through multi_trade.trading_pairs(account).
    pair_list: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # RETIRED (docs/safety/bot_wide_features.md): nothing reads this column any more. Which strategies trade is a bot-level setting (ENABLED_STRATEGIES), the same for every account. The column is kept only so no
    # migration is needed; ops/db/retire_extra_strategies.py clears the old values.
    extra_strategies: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # The most position value, as a multiple of capital, the customer lets the bot open on Futures (whole number 1 to 5; empty is read as 3, see leverage.py).
    # Applies to NEW entries only; Spot ignores it.
    max_leverage: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The equity the total loss stop (ACCOUNT_TOTAL_LOSS_STOP, docs/safety/risk_per_trade.md) measures from: the first healthy reading after the stop is switched on, or after the
    # customer's last reset. NULL = not set yet (the next healthy cycle sets it). Numbers and times only.
    loss_reference_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    loss_reference_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The customer's daily loss limit in USDT (docs/safety/account_daily_loss.md): no NEW entry for the rest of the local day once the account value is this much below the day-start
    # value. NULL = not set (a live account must set one). Lowering it applies at once; RAISING it is stored as pending and starts on `daily_loss_limit_pending_from` (a local day key,
    # YYYY-MM-DD, the next midnight in the account day time zone). `daily_loss_limit_is_default` is True while the amount is the one-time default the service gave an existing account.
    daily_loss_limit_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    daily_loss_limit_pending_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    daily_loss_limit_pending_from: Mapped[str | None] = mapped_column(String(10), nullable=True)
    daily_loss_limit_is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    notification_channel: Mapped[str] = mapped_column(String(20), nullable=False)
    # Null until the channel is actually linked (e.g. Telegram: the
    # customer has to tap a deep link before we have a chat_id -
    # see telegram_link_token below and api/routers/telegram.py).
    notification_target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # One-time token embedded in the Telegram deep link
    # (t.me/<bot>?start=<token>); cleared once the webhook resolves it to
    # a chat_id and fills in notification_target above.
    telegram_link_token: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)

    risk_pct: Mapped[float] = mapped_column(Float, default=1.0)

    # Paper-trading trial. `paper_balance` is the customer's simulated
    # equity while in the trial - trades placed during the trial execute
    # against a platform-level Binance testnet key (see .env.example),
    # but each customer's simulated P&L is tracked independently here so
    # testnet balances don't need to be provisioned per customer.
    trial_ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paper_balance: Mapped[float] = mapped_column(Float, default=10_000.0)
    live_bypass_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    live_bypass_disclosure_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # A SEPARATE gate from the bypass above. live_bypass_accepted_at only
    # ever meant "don't make me wait out the 7-day trial" - it says
    # nothing about which Binance environment to actually trade against.
    # live_trading_enabled_at is the one and only switch that lets
    # resolve_trading_mode (onboarding.py) ever return LIVE: paying,
    # finishing the trial, or accepting the bypass are all eligibility
    # conditions, never sufficient on their own. Cleared automatically
    # whenever the stored credential stops being mainnet-tagged (see
    # api/routers/account.py's credential-update endpoint) so swapping
    # back to a testnet key can't leave this account live-authorized
    # against nothing valid.
    live_trading_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    live_trading_disclosure_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The explicit "Start Bot" action - a SIXTH concept, separate from
    # all of the above. live_trading_enabled_at means "I accept the
    # risk and am authorized to go live"; bot_started_at means "I am
    # explicitly telling the bot to begin operating now." Enabling live
    # trading never sets this by itself. This is the fifth and final
    # condition resolve_trading_mode (onboarding.py) requires before it
    # will ever return LIVE - see that function for the full chain.
    # Cleared alongside live_trading_enabled_at whenever the stored
    # credential stops being mainnet-tagged (api/routers/account.py),
    # same reasoning: a "started" flag with nothing valid backing it is
    # a stale, confusing state, not a safety hole by itself (the mode
    # gate still blocks LIVE regardless), but there is no reason to
    # leave it lying around.
    bot_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # DEMO mode (DEMO_RUNNER, docs/safety/demo_runner.md): set by the customer's explicit action when separate demo keys are on file. Runs the full live path against Binance Futures Demo
    # Trading or Spot Testnet. Never set together with live trading; never mixed with live or paper records (trades.is_demo).
    demo_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How many live trades the customer lets the bot hold at once (1 to 3; NULL = 1). Read only while LIVE_MULTI_POSITION is on (live_multi.slot_cap).
    live_slots: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # How much of the customer's available Binance balance the bot may
    # use as its capital base for position sizing - NOT a transfer, the
    # funds never leave the customer's Binance account. None means
    # "not yet configured" and must NEVER be treated as "use everything
    # available" (see trader.py's _maybe_enter, which fails closed - no
    # entry, not "fall back to full balance" - when this is None for a
    # live-mode account). Enforced as a ceiling, not a guarantee: the
    # live balance is still read fresh from Binance at order time, and
    # the smaller of the two actually bounds position sizing.
    allocated_capital: Mapped[float | None] = mapped_column(Float, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_pnl_summary_date: Mapped[str | None] = mapped_column(String(10), nullable=True)  # "YYYY-MM-DD", UTC

    # Persisted runtime state, written every scheduler cycle (trader.py) so
    # the dashboard can show real status instead of assuming the bot is
    # working. last_scanned_at updates on every attempt, success or not;
    # last_signal/last_signal_at only update on a successful evaluation;
    # last_error/last_error_at are set on failure and cleared back to None
    # on the next success - "error" is deliberately not sticky forever,
    # it reflects the most recent cycle only. All customer-facing, so
    # last_error is always a short sanitized message (see
    # exchange.safe_error_message), never a raw exception or traceback.
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_signal: Mapped[str | None] = mapped_column(String(30), nullable=True)
    last_signal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set once, the first time this account's mode ever resolves to LIVE,
    # so the one-time "you're now live" Telegram message never repeats -
    # not cleared by pausing/resuming or by a later pair/market change.
    live_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Set (once, durably) the first time the stored Binance key is found to
    # have withdrawal permission. While set: NO new live entry, ever, even if
    # the permission is later removed on Binance - only replacing the
    # credential (api/routers/account.py) clears it. An already-open position
    # keeps being managed for risk reduction only. Being a column, it survives
    # restarts and makes the customer alert fire once per episode.
    withdrawal_blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    customer: Mapped["Customer"] = relationship(back_populates="account")
    credential: Mapped["ApiCredential"] = relationship(back_populates="account", uselist=False, cascade="all, delete-orphan")
    demo_credential: Mapped["DemoCredential | None"] = relationship(uselist=False, cascade="all, delete-orphan")
    trades: Mapped[list["Trade"]] = relationship(back_populates="account", cascade="all, delete-orphan")

    @property
    def has_mainnet_credential(self) -> bool:
        """The one check resolve_trading_mode (onboarding.py) trusts to
        ever allow LIVE - kept in exactly one place so trader.py and
        api/routers/account.py can't drift into checking it differently."""
        return self.credential is not None and self.credential.environment == "mainnet"


class ApiCredential(Base):
    """The customer's own exchange key - NOT necessarily mainnet, despite
    this class historically assuming that. `environment` says which
    Binance system this key is actually registered against ("testnet" |
    "mainnet" | "unknown"), set explicitly by the customer, never
    inferred. This is the only thing resolve_trading_mode trusts to ever
    allow LIVE: a key tagged anything other than "mainnet" can never be
    used for live trading, no matter what else is true about the account
    (see trader.py's _resolve_credentials and onboarding.py). Must be
    provisioned trade-only, no withdrawal permission (enforced on the
    exchange side at key-creation time, and spot-checked at runtime - see
    exchange.py)."""

    __tablename__ = "api_credentials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id"), nullable=False, unique=True)
    exchange: Mapped[str] = mapped_column(String(30), default="binance")
    # "unknown" is the deliberately-unprivileged default: a credential
    # that was never explicitly tagged must never be treated as mainnet.
    # See the migration that added this column for why existing rows
    # before this concept existed are backfilled to "unknown", not
    # "testnet" or "mainnet" - we genuinely don't know which they are.
    environment: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown", server_default="unknown")
    encrypted_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_api_secret: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    account: Mapped["TradingAccount"] = relationship(back_populates="credential")


class LegalAcceptance(Base):
    """One row per acceptance event - terms, privacy, or risk_disclosure -
    never overwritten and never backdated. A customer with no row for a
    given (document_type, version) has NOT accepted it, full stop; that
    includes every customer who existed before this table did, since the
    migration that introduces it adds an empty table, not fabricated
    history (see legal.py, which is the only module that reads/writes
    this and the single place "is this customer's acceptance current"
    is decided). No API key, secret, or other sensitive account data is
    ever stored here - just which document, which version, and when."""

    __tablename__ = "legal_acceptances"
    __table_args__ = (
        UniqueConstraint(
            "customer_id", "document_type", "version", name="uq_legal_acceptance_customer_document_version"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), nullable=False)
    document_type: Mapped[str] = mapped_column(String(20), nullable=False)  # "terms" | "privacy" | "risk_disclosure" | "risk_ack_high" | "risk_ack_very_high" (the last two: risk_limits.py)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# --- Trade lifecycle -------------------------------------------------------
#
# pending     live only. The intent row, committed BEFORE any order is sent
#             (write-ahead). The entry order may or may not exist at Binance;
#             only the reconciler/lifecycle resolves it. Never re-sent blindly.
# protecting  live only. Entry fill is known and persisted; the exchange-side
#             protective stop is not yet verified to exist.
# open        paper trade, or a live trade whose protective stop was verified.
# closing     exit lease: exactly one worker owns closing this trade.
# attention   needs the reconciler (and possibly the operator): unprotected,
#             unresolved entry, residual exposure, etc. Blocks new entries.
# closed      terminal, the trade had exposure and is now flat.
# void        terminal, the entry never happened (no exposure ever existed).
TRADE_PENDING = "pending"
TRADE_PROTECTING = "protecting"
TRADE_OPEN = "open"
TRADE_CLOSING = "closing"
TRADE_ATTENTION = "attention"
TRADE_CLOSED = "closed"
TRADE_VOID = "void"
NON_TERMINAL_TRADE_STATUSES = (TRADE_PENDING, TRADE_PROTECTING, TRADE_OPEN, TRADE_CLOSING, TRADE_ATTENTION)
TERMINAL_TRADE_STATUSES = (TRADE_CLOSED, TRADE_VOID)

PROTECTION_PENDING = "pending"
PROTECTION_PROTECTED = "protected"
PROTECTION_MISSING = "missing"
PROTECTION_TRIGGERED = "triggered"
PROTECTION_CANCELLED = "cancelled"


def _default_live_slot(context) -> int | None:
    """A live row inserted without a slot (older code paths, tests) takes slot 0, so the database keeps its one-live-trade rule for it; a paper row has none."""
    try:
        return None if context.get_current_parameters().get("is_paper") else 0
    except Exception:  # noqa: BLE001
        return None


class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (
        # The database-level position rule: at most ONE non-terminal trade per
        # (account, pair). Before the multi-trade foundation this was one per
        # account; that rule now lives in code (multi_trade.slot_cap: a LIVE
        # account is capped at 1 whatever the setting says; open_live_trade
        # refuses a second non-terminal trade before any write). The index still
        # stops a double entry on the same pair (double scheduler, retry after an
        # uncertain order) at the write-ahead INSERT, before any order is sent.
        # A second index keeps the old rule for rows with NO pair (from before that
        # column existed; SQLite and PostgreSQL treat NULLs as distinct in the first
        # index): at most one such non-terminal trade per account. New rows always
        # carry a pair. Partial unique indexes - supported by SQLite and PostgreSQL.
        Index(
            "uq_trades_one_nonterminal_per_pair",
            "account_id",
            "pair",
            unique=True,
            sqlite_where=text("status NOT IN ('closed', 'void')"),
            postgresql_where=text("status NOT IN ('closed', 'void')"),
        ),
        # The LIVE rule, back in the database (audit B1): at most one non-terminal LIVE trade per account whatever its pair. Without it two
        # scheduler processes could each pass the SELECT in lifecycle.open_live_trade and insert a live trade on a different pair. Paper rows
        # (is_paper true) are outside it, so paper multi-trade is unaffected.
        # Since LIVE_MULTI_POSITION (migration d9b5f7c2e4a6) the same rule is kept per SLOT: every live trade carries live_slot (0 for the first), and at most one non-terminal live trade may hold a slot. With the
        # switch off every live trade takes slot 0, which is exactly the old "one non-terminal live trade per account" rule, still enforced by the database.
        Index(
            "uq_trades_live_slot",
            "account_id",
            "live_slot",
            unique=True,
            sqlite_where=text("status NOT IN ('closed', 'void') AND NOT is_paper AND live_slot IS NOT NULL"),
            postgresql_where=text("status NOT IN ('closed', 'void') AND NOT is_paper AND live_slot IS NOT NULL"),
        ),
        Index(
            "uq_trades_one_nonterminal_no_pair",
            "account_id",
            unique=True,
            sqlite_where=text("status NOT IN ('closed', 'void') AND pair IS NULL"),
            postgresql_where=text("status NOT IN ('closed', 'void') AND pair IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id"), nullable=False)

    side: Mapped[str] = mapped_column(String(10), nullable=False)  # "long" | "short"
    is_paper: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # True for a trade placed in DEMO mode (real orders on Binance Demo Trading / Spot Testnet with the customer's own demo keys). Always False for live and paper. Live screens and figures exclude it.
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # The stop the trade was opened with. `stop_loss_price` is where the protective stop rests now (a trailing stop moves it); strategies that judge exits from the entry read this one. NULL on older rows.
    initial_stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The best price reached since the entry (maximum favourable excursion): the highest price for a long, the lowest for a short, from the live price and the candle highs and lows after the entry. Only ever moves in
    # the favourable direction. NULL on a trade opened before this column existed until the first round that manages it (docs/safety/profit_peak_tracking.md). Observation and exit management only: never read when deciding an entry.
    peak_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    trough_price: Mapped[float | None] = mapped_column(Float, nullable=True)  # the worst price reached since the entry (lowest for a long, highest for a short), never better than the entry; observation only (docs/safety/trough_price.md)
    # The exchange-held 1R take-profit (docs/safety/exchange_take_profit.md). `target_price` is the trigger planned when the trade opened (NULL = the trade owns no target and never gets one). `target_seq` numbers the target's
    # client ids (a cancelled id is never reused), `target_fails` counts consecutive failed placements, `target_state` is NULL | planned | active | unavailable (take_profit_unavailable: three failed tries, the stop stays, the owner was alerted).
    target_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_fails: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # The slot a LIVE trade holds (0, 1 or 2); NULL for paper. Unique among an account's non-terminal live trades, so the database still limits an account to its slots.
    live_slot: Mapped[int | None] = mapped_column(Integer, nullable=True, default=_default_live_slot)

    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    stop_loss_price: Mapped[float] = mapped_column(Float, nullable=False)

    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    close_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)  # "stop_loss" | "crossover_exit"

    # See the TRADE_* constants above. Default "open" is the paper-trade
    # path; live entries always start at "pending" (write-ahead).
    status: Mapped[str] = mapped_column(String(10), default=TRADE_OPEN)

    # Unified pair the trade was opened on (e.g. "BTC/USDT"), so managing
    # it never depends on whatever account.pair says later. NULL on rows
    # from before this column existed; callers fall back to account.pair.
    pair: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Which strategy opened the trade. NULL (also for every row from before this
    # column) means ema_cross_atr_v1; there is no backfill. Read it through
    # multi_trade.strategy_of(trade), never as a bare column.
    strategy_id: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # Exchange identifiers. Client order ids are NOT stored: they are a pure
    # function of trade.id (lifecycle.client_id), which is what makes every
    # retry idempotent. These hold the exchange-assigned ids for reference.
    entry_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exit_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    protective_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Which protective mechanism is resting: "stop_market_close" |
    # "stop_market_reduce" (Futures), "stop_loss" | "stop_loss_limit" (Spot).
    protective_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Spot STOP_LOSS_LIMIT only: the limit price below the trigger.
    protective_limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    # NULL for paper trades and rows from before protective stops existed.
    protection_status: Mapped[str | None] = mapped_column(String(12), nullable=True)
    protection_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Short machine code for why a trade is in "attention" (never shown raw
    # to customers, never contains exchange text).
    attention_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Spot only: base-asset commission taken from the entry fill. The
    # protected/exitable quantity is filled quantity minus this.
    entry_fee_base: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The ACTUAL commission of the entry and the exit fills, in the quote currency (USDT), from the exchange's own fill records (docs/safety/fee_capture.md). NULL = not captured or not exactly
    # known (no fee data, or a fee paid in an asset the bot cannot value such as BNB). Paper rows stay NULL. Reporting only: nothing in the trading path reads these.
    entry_fee_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_fee_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Futures funding (docs/safety/net_pnl.md): the sum of the account's FUNDING_FEE income on this symbol over the holding period, in the quote currency, from the account's own income history, SIGNED from the
    # account's side (negative = paid, positive = received). NULL = not read yet or the read failed (never guessed); 0.0 = the read worked and there was none. A Spot trade is written 0.0 at close. Reporting and the cost
    # buffer only: a failed read never blocks a close. `funding_read_at` is when it was last read (an open trade is re-read at most every 30 minutes).
    funding_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    funding_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A commission paid in an asset the bot does not value (BNB): the asset and the total amount of it, recorded as paid. The quote-currency fee stays NULL (it is never guessed), so net stays unknown for that trade.
    fee_asset: Mapped[str | None] = mapped_column(String(12), nullable=True)
    fee_asset_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Counters that make every retry idempotent without storing client ids:
    # the client order id of the Nth protective stop / exit order is a pure
    # function of (trade.id, role, N). The counter is committed BEFORE the
    # order is sent, so after any crash or lost response the same N is
    # looked up (and adopted or safely re-sent) rather than a fresh id
    # being invented. N only advances when the previous attempt is known
    # to be terminal. NULL (legacy rows) reads as 0.
    protection_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0, server_default="0")
    exit_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0, server_default="0")

    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    account: Mapped["TradingAccount"] = relationship(back_populates="trades")


class PaymentEvent(Base):
    """One row per payment-provider event that was ACCEPTED, so a repeated delivery of the same event is recognised
    and does nothing (F-01). Written only when PAYSTACK_STRICT_VERIFY is on; with it off nothing reads or writes
    this table. Holds no card data, no secret and no raw payload: only the provider's reference, the amounts and a
    short outcome code. The unique constraint on (provider, event_key) is what makes replays harmless, even if two
    deliveries race."""

    __tablename__ = "payment_events"
    __table_args__ = (UniqueConstraint("provider", "event_key", name="uq_payment_events_provider_event_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    event_key: Mapped[str] = mapped_column(String(160), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    customer_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    amount: Mapped[int | None] = mapped_column(Integer, nullable=True)  # minor units, as the provider reports it
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)  # "applied" | "already_paid"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PaymentReference(Base):
    """A payment reference this application issued at /initialize (F-01 follow-up). Recorded only while
    PAYSTACK_STRICT_VERIFY is `log` or `enforce`. It lets a customer who started checkout twice pay either link: the
    webhook is matched against every reference issued to that customer, not only the latest one, and against the
    price at the time of issue. Holds no card data, no email and no secret. Nothing reads it while the mode is off."""

    __tablename__ = "payment_references"
    __table_args__ = (UniqueConstraint("provider", "reference", name="uq_payment_references_provider_reference"),
                      Index("ix_payment_references_customer_id", "customer_id"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    reference: Mapped[str] = mapped_column(String(100), nullable=False)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # the price asked for, in minor units
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
class Subscription(Base):
    """One subscription per customer (designs/03 section 4). Absent for every existing customer: a customer with
    `has_paid` and no row is a legacy lifetime customer. Holds no card data, no key and no provider secret; the provider
    reference is an opaque id. Nothing reads or writes this table while SUBSCRIPTION_BILLING_ENABLED is off."""

    __tablename__ = "subscriptions"
    __table_args__ = (UniqueConstraint("customer_id", name="uq_subscriptions_customer_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # active | cancelled | expired
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(20), nullable=True)  # paystack | nowpayments | manual
    provider_subscription_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    customer: Mapped["Customer"] = relationship(back_populates="subscription")


class SubscriptionToken(Base):
    """The provider's subscription "email token", ENCRYPTED with ENCRYPTION_KEY (designs/03, Stage 1). Paystack needs it to
    cancel a subscription through the API. It is a secret: never logged, never returned by any endpoint, never in a
    message. A separate NEW table (not a new column on `subscriptions`) so that deploying this code before the migration
    runs cannot break the existing table: create_all() makes this table at start, and nothing reads it while
    SUBSCRIPTION_BILLING_ENABLED is off."""

    __tablename__ = "subscription_tokens"
    __table_args__ = (UniqueConstraint("subscription_id", name="uq_subscription_tokens_subscription_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class BillingNotice(Base):
    """A customer-facing billing notice that was raised once for one period (designs/03 Stage 3 start): "your renewal failed",
    "your card is about to expire", "your subscription ends soon". The unique key (customer, kind, period) is what makes a
    notice go out ONCE per period however often Paystack redelivers the event. Holds fixed codes and dates only: no text from
    the provider, no email, no secret. Nothing reads or writes it while SUBSCRIPTION_BILLING_ENABLED is off."""

    __tablename__ = "billing_notices"
    __table_args__ = (UniqueConstraint("customer_id", "kind", "period_key", name="uq_billing_notices_customer_kind_period"),
                      Index("ix_billing_notices_customer_id", "customer_id"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)  # renewal_failed | card_expiring | period_end_soon
    period_key: Mapped[str] = mapped_column(String(40), nullable=False)  # ISO instant of the period end the notice is about
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class StrategyPause(Base):
    """A strategy paused for one account and mode by a strategy guard (docs/safety/strategy_guards.md): a loss streak, or a negative
    expectancy over the last trades. Only written in enforce mode. A pause is active while `released_at` is empty and `resume_at` is
    empty or in the future; an expectancy pause has no `resume_at`, so it ends ONLY when the owner releases it
    (`python -m mba_bot.strategy_pause release`). After a pause ends, only trades closed after that moment count towards the same
    guard again. Holds codes, numbers and times only: no secret, no e-mail."""

    __tablename__ = "strategy_pauses"
    __table_args__ = (Index("ix_strategy_pauses_account_strategy", "account_id", "strategy_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    strategy_id: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str] = mapped_column(String(40), nullable=False)  # strategy_loss_streak_pause | strategy_expectancy_pause
    is_paper: Mapped[bool] = mapped_column(Boolean, nullable=False)
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    resume_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(200), nullable=True)  # short numbers, for the owner


class AccountDayEquity(Base):
    """The equity an account started its local day with (ACCOUNT_DAILY_LOSS_PCT, docs/safety/account_daily_loss.md), persisted so a restart mid-day does not reset the
    reference. One row per account and local day. `last_equity` / `last_equity_at` is the most recent sample taken that day: the next day's start is taken from it when
    it was sampled within an hour of midnight, otherwise from the first read of the day (`approximate`). Numbers and times only."""

    __tablename__ = "account_day_equity"
    __table_args__ = (UniqueConstraint("account_id", "day_key", name="uq_account_day_equity_account_day"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)  # local calendar day, YYYY-MM-DD
    start_equity: Mapped[float] = mapped_column(Float, nullable=False)
    approximate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_equity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AccountLossPause(Base):
    """Audit row for an account-wide daily loss pause: new entries stop until `ends_at` (the next local midnight). Written once per account and local day.
    It ends by itself; nothing releases it earlier. Numbers and times only."""

    __tablename__ = "account_loss_pauses"
    __table_args__ = (UniqueConstraint("account_id", "kind", "day_key", name="uq_account_loss_pauses_account_kind_day"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # daily_loss
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    start_equity: Mapped[float] = mapped_column(Float, nullable=False)
    equity_at_hit: Mapped[float] = mapped_column(Float, nullable=False)
    loss_pct: Mapped[float] = mapped_column(Float, nullable=False)
    limit_pct: Mapped[float] = mapped_column(Float, nullable=False)  # the limit as a percent of the day-start value (for the dollar limit: limit_usd / start_equity)
    limit_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # the dollar amount that was in force when the pause was written (NULL on rows from the old percent rule)
    timezone_name: Mapped[str] = mapped_column(String(40), nullable=False)


class DemoCredential(Base):
    """The customer's DEMO keys (Binance Futures Demo Trading or Spot Testnet), kept apart from `api_credentials` so a demo key can never be read as a live one and a live key never as a demo one.
    Encrypted at rest like every other credential. Used only when the account is in DEMO mode, always against the demo endpoint."""

    __tablename__ = "demo_credentials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id"), nullable=False, unique=True)
    encrypted_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_api_secret: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PairSkip(Base):
    """Why a pair was skipped for an account (SMALL_CAPITAL_PAIRS, docs/safety/small_capital_pairs.md): one row per account, pair, reason and UTC day, with a count. Numbers only."""

    __tablename__ = "pair_skips"
    __table_args__ = (UniqueConstraint("account_id", "pair", "reason", "day_key", name="uq_pair_skips_account_pair_reason_day"), Index("ix_pair_skips_last_seen", "last_seen"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    pair: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    capital: Mapped[float | None] = mapped_column(Float, nullable=True)
    leverage_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    min_capital: Mapped[float | None] = mapped_column(Float, nullable=True)


class AccountTotalLossStop(Base):
    """Audit row for a total loss stop: new live entries stop from `triggered_at` until the customer resets it (`reset_at`). Never ends by itself. Numbers and times only."""

    __tablename__ = "account_total_loss_stops"
    __table_args__ = (Index("ix_account_total_loss_stops_account", "account_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    reference_equity: Mapped[float] = mapped_column(Float, nullable=False)
    equity_at_hit: Mapped[float] = mapped_column(Float, nullable=False)
    loss_pct: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_pct: Mapped[float] = mapped_column(Float, nullable=False)
    risk_pct: Mapped[float] = mapped_column(Float, nullable=False)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BillingPayment(Base):
    """One issued payment (designs/03 section 4): what we asked for and what came back. Written by the provider
    stages, not by Stage 0. Holds no card data and no email: the reference is our own opaque token."""

    __tablename__ = "billing_payments"
    __table_args__ = (UniqueConstraint("provider", "reference", name="uq_billing_payments_provider_reference"),
                      Index("ix_billing_payments_customer_id", "customer_id"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    reference: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    usd_value: Mapped[float | None] = mapped_column(Numeric(18, 6), nullable=True)  # for crypto invoices
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")  # pending|paid|underpaid|expired|failed|refunded
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True)


class TradeTelemetry(Base):
    """Research context recorded when a trade is opened (telemetry.py).

    One row per trade, written only when TRADE_TELEMETRY is on, and never read
    by the trading path. Everything that can be derived later from the Trade
    row itself (R-multiple, hold time, gross P&L, slippage against
    `signal_price`) is deliberately NOT stored here; only what cannot be
    reconstructed afterwards is: the signal as it looked at decision time, the
    sizing inputs, and the market features. The cost columns are filled by the
    optional read-only enrichment tool, never by the trading path."""

    __tablename__ = "trade_telemetry"

    trade_id: Mapped[str] = mapped_column(String(36), ForeignKey("trades.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)

    strategy_id: Mapped[str] = mapped_column(String(40), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(16), nullable=False)
    strategy_params_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    mode: Mapped[str] = mapped_column(String(8), nullable=False)  # "paper" | "live"
    market_type: Mapped[str] = mapped_column(String(10), nullable=False)
    pair: Mapped[str] = mapped_column(String(20), nullable=False)
    pair_selection_mode: Mapped[str | None] = mapped_column(String(10), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)

    signal_type: Mapped[str] = mapped_column(String(24), nullable=False)
    signal_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    signal_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    candle_ts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # last candle open time, ms
    atr: Mapped[float | None] = mapped_column(Float, nullable=True)
    atr_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    fast_ema: Mapped[float | None] = mapped_column(Float, nullable=True)
    slow_ema: Mapped[float | None] = mapped_column(Float, nullable=True)

    effective_capital: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    planned_risk_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    planned_quantity: Mapped[float | None] = mapped_column(Float, nullable=True)
    planned_notional: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_distance_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    account_leverage: Mapped[float | None] = mapped_column(Float, nullable=True)

    auto_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    auto_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    auto_candidates: Mapped[int | None] = mapped_column(Integer, nullable=True)

    features_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Exact exchange costs, filled after the fact by the read-only enrichment
    # tool (research/enrich.py). NULL = not measured; reports then use the
    # modelled estimate and say so.
    entry_fee_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_fee_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    funding_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    costs_enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DecisionLog(Base):
    """One row per distinct strategy decision worth studying (telemetry.py).

    Only actionable moments are logged (a crossover was seen, an entry was
    attempted, an Auto scan picked or skipped a pair), never every idle
    5-minute poll, and the same decision on the same candle is written once.
    `detail_json` holds small, non-sensitive numbers only."""

    __tablename__ = "decision_log"
    __table_args__ = (
        Index("ix_decision_log_ts", "ts"),
        Index("ix_decision_log_account_ts", "account_id", "ts"),
        Index("ix_decision_log_reason", "reason_code"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Plain string, not a foreign key: a log row must never block or be
    # blocked by account maintenance.
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    market_type: Mapped[str] = mapped_column(String(10), nullable=False)
    pair: Mapped[str | None] = mapped_column(String(20), nullable=True)
    strategy_id: Mapped[str] = mapped_column(String(40), nullable=False)
    stage: Mapped[str] = mapped_column(String(16), nullable=False)  # signal | entry | auto_scan
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)  # accepted | rejected | skipped
    reason_code: Mapped[str] = mapped_column(String(48), nullable=False)
    signal: Mapped[str | None] = mapped_column(String(24), nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    candle_ts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trade_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class DataRequest(Base):
    """A customer's request to export or delete their data (docs/commercial_readiness.md, api/routers/privacy.py). A record for the operator to act on, nothing more: no row deletes anything by itself,
    and the request text holds no free text from the customer (no key, no message). Kept after it is handled, as proof of what was asked and when."""

    __tablename__ = "data_requests"
    __table_args__ = (Index("ix_data_requests_customer_id", "customer_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # export | deletion
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open")  # open | done | declined
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KillSwitch(Base):
    """The operator kill switch (docs/safety/kill_switch.md): ONE row, id 1. `engaged` stops NEW live entries on every
    account; open positions keep being managed. Written only by `python -m mba_bot.killswitch` (and the first-run seed);
    read fresh by the scheduler. Absent, unreadable or malformed counts as engaged (fail closed)."""

    __tablename__ = "kill_switch"
    __table_args__ = (CheckConstraint("id = 1", name="ck_kill_switch_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    engaged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    changed_by: Mapped[str | None] = mapped_column(String(60), nullable=True)


class KillSwitchEvent(Base):
    """Append-only audit of every kill switch change. Never updated or deleted by the application."""

    __tablename__ = "kill_switch_events"
    __table_args__ = (Index("ix_kill_switch_events_at", "at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    action: Mapped[str] = mapped_column(String(12), nullable=False)  # engage | release | seed
    actor: Mapped[str] = mapped_column(String(60), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    prev_engaged: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class AdminTotp(Base):
    """One row per admin who enrolled a TOTP authenticator (docs/security/admin_dashboard.md). Written ONLY by the command-line enrolment tool run by the owner on the server (and by the login route for
    the replay, failure and lock counters). The secret is ENCRYPTED with the same Fernet key as the exchange credentials and is never returned by any route. Recovery codes are stored hashed, one JSON list of
    salt and digest pairs; a used code is removed. `last_step` is the last accepted 30-second time step, so a code cannot be used twice. Nothing reads this table while ADMIN_DASHBOARD_ENABLED is off."""

    __tablename__ = "admin_totp"

    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id"), primary_key=True)
    secret_enc: Mapped[str] = mapped_column(Text, nullable=False)
    recovery_hashes: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    last_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    enrolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AdminAudit(Base):
    """Append-only record of admin activity: one row per admin request and per admin sign-in attempt. Holds the admin's customer id, the time, a fixed action word, the path, the HTTP status and a short
    detail (for a reveal: the reason the admin typed). No email, no IP address, no secret. Written only by the admin routes; never updated or deleted by the application."""

    __tablename__ = "admin_audit"
    __table_args__ = (Index("ix_admin_audit_customer_at", "customer_id", "at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    path: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[int] = mapped_column(Integer, nullable=False)
    detail: Mapped[str | None] = mapped_column(String(200), nullable=True)


class AlertMark(Base):
    """When a customer alert for one account, pair and reason was last sent (protection_guard.claim_alert). It lives in the database, not in process memory, so a restart or a second scheduler process cannot
    repeat an alert inside `protection_alert_repeat_hours`. Holds an account id, a pair, a fixed reason code and a time: no text, no secret. Nothing else reads it."""

    __tablename__ = "alert_marks"

    account_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    pair: Mapped[str] = mapped_column(String(20), primary_key=True)
    reason: Mapped[str] = mapped_column(String(48), primary_key=True)
    last_alert_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OperatorSetting(Base):
    """One operator switch edited from the admin dashboard (docs/safety/operator_settings.md). NON-SECRET values only: a boolean, a number or one of a fixed list of words, never free text, so a secret cannot be typed into
    it. Only keys on the allowlist in operator_settings.py are ever written or read. A missing row means "use the environment value", so an empty table changes nothing. The old code ignores this table. NEW table, no migration: init_db() creates it on start (create_all)."""

    __tablename__ = "operator_settings"

    key: Mapped[str] = mapped_column(String(48), primary_key=True)
    value: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_by: Mapped[str | None] = mapped_column(String(36), nullable=True)


class AdminChange(Base):
    """Append-only record of every change an admin makes through the dashboard: a setting, or an action on one customer. Who (the admin's customer id), when, what, the old and the new value (short, never a secret,
    never an email) and the reason the admin typed. Never updated or deleted by the application."""

    __tablename__ = "admin_changes"
    __table_args__ = (Index("ix_admin_changes_at", "at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    admin_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)  # setting | action
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str] = mapped_column(String(80), nullable=False)  # a setting key, or a customer or request id
    old: Mapped[str | None] = mapped_column(String(120), nullable=True)
    new: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)


class CustomerNote(Base):
    """A note an admin attached to a customer, for the operator's own records. Visible only in the admin dashboard; never shown to the customer."""

    __tablename__ = "customer_notes"
    __table_args__ = (Index("ix_customer_notes_customer", "customer_id", "at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    admin_id: Mapped[str] = mapped_column(String(36), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    note: Mapped[str] = mapped_column(String(500), nullable=False)


class EmailToken(Base):
    """A single-use, expiring token for an email link (docs/safety/email_and_recovery.md): `verify` (confirm the address) or `reset` (new password). Only the SHA-256 of the token is stored; the token itself is
    in the email and nowhere else. Used once (`used_at`), expires (`expires_at`). NEW table, no migration: init_db() creates it on start; the old code ignores it."""

    __tablename__ = "email_tokens"
    __table_args__ = (Index("ix_email_tokens_customer_purpose", "customer_id", "purpose", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    customer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    purpose: Mapped[str] = mapped_column(String(10), nullable=False)  # verify | reset
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CustomerEmailState(Base):
    """Per customer: when the address was verified, and whether the customer opted out of NON-ESSENTIAL mail (reminders and product notices). Essential mail (verification, password reset, a service-affecting
    billing notice) ignores the opt-out. A missing row means not verified, not opted out and no session ended by a reset. NEW table, no migration."""

    __tablename__ = "customer_email_state"

    customer_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notices_opt_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Set by a successful password reset: a session token issued before this moment is refused (api/deps.py). NULL = no reset yet, nothing refused. A column of this NEW table, so no migration.
    sessions_valid_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Take-profit layer: one row per trade and level (docs/safety/take_profit_management.md, Part 2). Written before any order is sent; a level is never ordered twice.
TP_PENDING, TP_SENT, TP_FILLED, TP_FAILED, TP_SKIPPED, TP_MERGED = "pending", "sent", "filled", "failed", "skipped", "merged"
TP_TERMINAL = (TP_FILLED, TP_FAILED, TP_SKIPPED, TP_MERGED)


class TradeTpLevel(Base):
    __tablename__ = "trade_tp_levels"
    __table_args__ = (UniqueConstraint("trade_id", "level", name="uq_trade_tp_level"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trade_id: Mapped[str] = mapped_column(ForeignKey("trades.id"), nullable=False, index=True)
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    target_kind: Mapped[str] = mapped_column(String(4), nullable=False)  # "r" | "pct"
    target_value: Mapped[float] = mapped_column(Float, nullable=False)
    target_price: Mapped[float] = mapped_column(Float, nullable=False)
    close_pct: Mapped[float] = mapped_column(Float, nullable=False)
    stop_action: Mapped[str] = mapped_column(String(16), nullable=False)
    planned_qty: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default=TP_PENDING)
    reason: Mapped[str | None] = mapped_column(String(60), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    client_order_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    filled_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fee_quote: Mapped[float | None] = mapped_column(Float, nullable=True)
    fee_asset: Mapped[str | None] = mapped_column(String(12), nullable=True)
    funding_alloc: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stop_state: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")  # none_needed | pending | done | failed
    stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    funding_mark: Mapped[float | None] = mapped_column(Float, nullable=True)  # the trade's funding total (signed) at the moment this level closed: the next allocation starts from it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TakeProfitSetting(Base):
    """The take-profit levels chosen for one account (docs/safety/take_profit_management.md): JSON text validated by take_profit.validate_config. No row = the global default preset. Its own table, so the
    existing trades and accounts tables are not changed: the layer is inert, and the code safe to deploy, before the migration is run."""

    __tablename__ = "take_profit_settings"

    account_id: Mapped[str] = mapped_column(ForeignKey("trading_accounts.id"), primary_key=True)
    config: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
