"""The shared event loop: one process, iterating every active customer
account each poll interval, concurrently via asyncio.

See ARCHITECTURE.md for why this is one shared loop rather than one OS
process per customer. The properties this module has to preserve:

* ISOLATION without processes. One account's cycle can fail, stall or be slow
  without stopping another's. `_guarded_cycle` never lets an exception escape,
  and `run_once` neither waits on a straggler nor lets one pile up.
* NO WRITE LOCK ACROSS A SUSPENSION. Cycles overlap on the event loop, each
  with its own SQLite connection. SQLite has one database-wide write lock, and
  sqlite3 waits for it SYNCHRONOUSLY, freezing the whole loop. If a cycle held
  that lock across an `await` (an exchange call, Telegram) a second cycle's
  write would block the loop - so the first could never resume to release it -
  and fail after the busy timeout. That is how a newer account used to be
  starved forever, silently, by an older one. Scheduler sessions therefore
  never flush implicitly (`session_scope(autoflush=False)`): they write only at
  explicit commits, each a short synchronous stretch, so cycles cannot contend.
* NOTHING FAILS SILENTLY. Every failure is logged with the account id we
  already hold (never read from an ORM object: after a failed flush that very
  read raises and used to swallow the error), a failed session is rolled back,
  the failure is recorded on the account from a fresh session, and every task
  outcome is inspected rather than discarded.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from . import exchange, exchange_target, lock_watch, opportunity
from .config import Settings
from .db import list_active_accounts, list_live_unsettled_trades, list_open_stop_limit_trades, session_scope
from .models import PROTECTION_PROTECTED, TRADE_OPEN, TradingAccount
from .notifications import build_notifier
from .operator_settings import effective_settings
from .trader import check_targets_account, process_account, reconcile_account

logger = logging.getLogger(__name__)

# One lock per account, shared by the main poll loop and the fast recovery
# loop, so the two never work the same account concurrently inside this
# process (the database claims and deterministic order ids cover the rest).
_account_locks: dict[str, asyncio.Lock] = {}

# Cycles that outlived the round watchdog and are still running. Strong
# references, so they cannot be garbage collected mid-flight.
_stragglers: set[asyncio.Task] = set()

# Customer-facing (and safe) text stored when a cycle could not even save its state.
CYCLE_FAILED_MESSAGE = (
    "The last check could not be completed because of a temporary internal problem. "
    "It will retry automatically on the next check."
)

OK, SKIPPED, FAILED = "ok", "skipped", "failed"

# The main round waits this long for an account whose lock the recovery check holds, inside that account's own task (other accounts start at once), before it skips the account as it always did. A healthy
# recovery pass is short, so the wait almost always ends in a normal round instead of a skipped one (a live round is 300 s apart: a skip costs about five minutes). It is capped at LOCK_WAIT_MAX_FRACTION of
# the round watchdog (CYCLE_WATCHDOG_SECONDS, default 120) so a waiting task can never use up the time the watchdog gives its cycle.
LOCK_WAIT_SECONDS = 20.0
LOCK_WAIT_MAX_FRACTION = 0.25


def _lock_for(account_id: str) -> asyncio.Lock:
    lock = _account_locks.get(account_id)
    if lock is None:
        lock = _account_locks[account_id] = asyncio.Lock()
    return lock


def _log_failure(account_id: str, what: str, exc: BaseException) -> None:
    """Log a scheduler failure using ONLY the account id already in hand.

    Never read the id (or anything) from an ORM object here: after a failed
    flush the session's objects are expired and unreadable until a rollback,
    and `account.id` inside the old `except` block raised, so the original
    error was never logged and vanished into `gather`."""
    # The phrase "error during ..." is what operators already grep the journal for.
    logger.error("account %s: error during %s: %s: %s", account_id, what, type(exc).__name__, exc, exc_info=exc)


def _persist_cycle_failure(account_id: str, *, scanned: bool) -> None:
    """Best effort, on a FRESH session: leave evidence on the account that its
    cycle ran but could not save normally. Never raises."""
    now = datetime.now(timezone.utc)
    try:
        with session_scope(autoflush=False) as session:
            account = session.get(TradingAccount, account_id)
            if account is not None:
                if scanned:
                    account.last_scanned_at = now
                account.last_error = CYCLE_FAILED_MESSAGE
                account.last_error_at = now
    except Exception as exc:
        _log_failure(account_id, "recording the failure on the account", exc)


async def _guarded_cycle(account_id: str, settings: Settings, work, *, label: str, require_active: bool, scanned: bool) -> str:
    """Run `work(session, account, notifier)` for one account in its own
    transaction scope. Never raises (except cancellation). Returns OK, SKIPPED
    or FAILED."""
    outcome = OK
    needs_record = False
    try:
        with session_scope(autoflush=False) as session:
            account = session.get(TradingAccount, account_id)
            if account is None or (require_active and not account.is_active):
                return SKIPPED
            channel = account.notification_channel
            try:
                notifier = build_notifier(
                    channel,
                    telegram_bot_token=settings.telegram_bot_token,
                    whatsapp_provider_token=settings.whatsapp_provider_token,
                )
            except Exception as exc:
                _log_failure(account_id, f"building the notification channel ({channel})", exc)
                return FAILED
            try:
                await work(session, account, notifier)
            except Exception as exc:
                outcome = FAILED
                _log_failure(account_id, label, exc)
                if not session.is_active:
                    # A failed flush/commit leaves the transaction unusable until rolled back.
                    session.rollback()
                    needs_record = True
    except Exception as exc:  # session setup, or the commit when the scope exits (e.g. "database is locked")
        outcome = FAILED
        needs_record = True
        _log_failure(account_id, f"saving the state after {label}", exc)
    if needs_record:
        _persist_cycle_failure(account_id, scanned=scanned)
    return outcome


async def _run_one(account_id: str, settings: Settings, slots: asyncio.Semaphore | None = None) -> str:
    # The per-account lock first, the shared slot second: waiting for a busy
    # account must never hold a slot another account could use.
    async with _lock_for(account_id):
        if slots is None:
            return await _run_one_locked(account_id, settings)
        async with slots:
            return await _run_one_locked(account_id, settings)


def lock_wait_seconds(settings: Settings) -> float:
    return max(0.0, min(LOCK_WAIT_SECONDS, settings.cycle_watchdog_seconds * LOCK_WAIT_MAX_FRACTION))


async def _run_one_after_wait(account_id: str, settings: Settings, slots: asyncio.Semaphore | None = None, gave_up: list | None = None) -> str:
    """`_run_one` for an account whose lock is held right now: wait up to `lock_wait_seconds` for it (this task only), then run exactly as `_run_one` does (lock first, slot second). Still held after the wait:
    skip with the same warning as before and record the account in `gave_up`, so the round line counts it as skipped exactly as before."""
    lock = _lock_for(account_id)
    waited_from = time.monotonic()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=lock_wait_seconds(settings))
    except asyncio.TimeoutError:
        logger.warning("account %s: its previous cycle is still running, skipping this round", account_id)
        if gave_up is not None:
            gave_up.append(account_id)
        return SKIPPED
    try:
        logger.info("account %s: waited %.1fs for the recovery check to release the account, then ran this round", account_id, time.monotonic() - waited_from)
        if slots is None:
            return await _run_one_locked(account_id, settings)
        async with slots:
            return await _run_one_locked(account_id, settings)
    finally:
        lock.release()


async def _run_one_locked(account_id: str, settings: Settings) -> str:
    async def work(session, account, notifier):
        await process_account(session, account, settings, notifier)

    return await _guarded_cycle(
        account_id, settings, work, label="processing cycle", require_active=True, scanned=True
    )


def _report_finished(account_id: str, task: asyncio.Task, label: str) -> str:
    """Inspect a finished cycle task - its outcome is never discarded."""
    if task.cancelled():
        logger.warning("account %s: %s was cancelled", account_id, label)
        return FAILED
    exc = task.exception()
    if exc is not None:  # _guarded_cycle never raises, so this is a bug if it ever happens
        _log_failure(account_id, label, exc)
        return FAILED
    return task.result()


def _straggler_finished(account_id: str, label: str, task: asyncio.Task) -> None:
    _stragglers.discard(task)
    outcome = _report_finished(account_id, task, label)
    logger.warning("account %s: the %s that exceeded the watchdog has now finished (%s)", account_id, label, outcome)


async def _wait_round(tasks: dict[asyncio.Task, str], *, timeout: float, label: str) -> dict[str, int]:
    """Wait for a round of per-account tasks, but only up to `timeout`. A task
    that is still running is reported and left to finish (never cancelled: it
    may be mid-order); it no longer holds up the round."""
    counts = {OK: 0, SKIPPED: 0, FAILED: 0, "running": 0}
    if not tasks:
        return counts
    done, pending = await asyncio.wait(tasks.keys(), timeout=timeout)
    for task in done:
        counts[_report_finished(tasks[task], task, label)] += 1
    for task in pending:
        account_id = tasks[task]
        counts["running"] += 1
        logger.warning(
            "account %s: %s still running after %.0fs; other accounts carry on and this one is skipped until it finishes",
            account_id, label, timeout,
        )
        _stragglers.add(task)
        task.add_done_callback(lambda t, a=account_id, lb=label: _straggler_finished(a, lb, t))
    return counts


async def run_once(settings: Settings) -> None:
    exchange.begin_round()  # a failed Binance bracket read is journalled once per pair and cause per round (exchange.warn_tiers)
    with session_scope() as session:
        account_ids = [a.id for a in list_active_accounts(session)]
    opportunity.prune_due(settings)  # the ledger's daily retention delete: its own short transactions, here, before any cycle starts (never on a trading session)

    if not account_ids:
        logger.info("no active accounts to process")
        return

    started = time.monotonic()
    slots = asyncio.Semaphore(max(1, settings.max_concurrent_cycles))
    tasks: dict[asyncio.Task, str] = {}
    gave_up: list[str] = []  # accounts whose lock was still held after the wait
    for account_id in account_ids:
        if _lock_for(account_id).locked():
            tasks[asyncio.ensure_future(_run_one_after_wait(account_id, settings, slots, gave_up))] = account_id  # waits inside its own task; skipped (warning, counted) only if still held after the wait
            continue
        tasks[asyncio.ensure_future(_run_one(account_id, settings, slots))] = account_id

    counts = await _wait_round(tasks, timeout=settings.cycle_watchdog_seconds, label="processing cycle")
    level = logging.WARNING if counts[FAILED] or counts["running"] else logging.INFO
    logger.log(
        level,
        "scheduler round complete: %d active account(s), %d ok, %d failed, %d still running, %d skipped, %.1fs",
        len(account_ids), counts[OK], counts[FAILED], counts["running"], len(account_ids) - len(tasks) + len(gave_up), time.monotonic() - started,
    )


async def _recover_one(
    account_id: str, settings: Settings, *, current_price: float | None = None, pair: str | None = None,
    slots: asyncio.Semaphore | None = None, targets_only: bool = False,
) -> str:
    async def work(session, account, notifier):
        if targets_only:
            await check_targets_account(session, account, settings, notifier)
            return
        await reconcile_account(session, account, settings, notifier, current_price=current_price, pair=pair)

    async with _lock_for(account_id):
        if slots is None:
            # Not require_active: an open position is managed even on an account switched off.
            return await _guarded_cycle(account_id, settings, work, label="reconciliation", require_active=False, scanned=False)
        async with slots:
            return await _guarded_cycle(account_id, settings, work, label="reconciliation", require_active=False, scanned=False)


async def recover_once(settings: Settings, *, include_healthy: bool = False) -> None:
    """Reconcile live trades that are not in a healthy, verified-protected
    state (pending entry, protecting, closing, attention, or open with no
    verified stop). With `include_healthy`, every non-terminal live trade -
    used once at startup so nothing is trusted from SQLite alone."""
    with session_scope() as session:
        account_ids = sorted(
            {
                t.account_id
                for t in list_live_unsettled_trades(session)
                if include_healthy or t.status != TRADE_OPEN or t.protection_status != PROTECTION_PROTECTED
            }
        )
    with session_scope() as session:  # the exchange-held target (exchange_target.py): healthy open trades that OWN a target, and targets that closed a moment ago, are checked every round, whatever the setting says now
        target_live, target_recent = exchange_target.accounts_to_check(session, datetime.now(timezone.utc))
    target_accounts = sorted((target_live | target_recent) - set(account_ids))
    if account_ids:
        logger.info("reconciling %d account(s) with live trades needing attention", len(account_ids))
        slots = asyncio.Semaphore(max(1, settings.max_concurrent_cycles))
        tasks = {asyncio.ensure_future(_recover_one(a, settings, slots=slots)): a for a in account_ids}
        await _wait_round(tasks, timeout=settings.cycle_watchdog_seconds, label="reconciliation")
    if target_accounts:
        slots = asyncio.Semaphore(max(1, settings.max_concurrent_cycles))
        tasks = {asyncio.ensure_future(_recover_one(a, settings, slots=slots, targets_only=True)): a for a in target_accounts}
        await _wait_round(tasks, timeout=settings.cycle_watchdog_seconds, label="exchange take-profit check")


async def monitor_stop_limits_once(settings: Settings) -> None:
    """Fast protection-health watch for Spot positions guarded by a
    STOP_LOSS_LIMIT, whose protection can silently stop working: if the
    price gaps through the limit the order rests unfilled.

    Traffic is bounded: with no such position nothing is called at all;
    otherwise ONE public ticker call per distinct symbol per pass, shared by
    every customer (no credentials, minimal weight). Only a position whose
    price has actually reached its trigger gets authenticated calls, and
    only until it is resolved. For those, trader.reconcile_account establishes
    the order's true state; lifecycle.monitor_trade then closes it if the
    price is through the executable limit (cancel -> confirm -> market-close
    the remainder), through the same exit lease as every other exit."""
    with session_scope() as session:
        watched = [(t.account_id, t.pair or session.get(TradingAccount, t.account_id).pair, t.stop_loss_price)
                   for t in list_open_stop_limit_trades(session)]
    if not watched:
        return

    symbols = sorted({exchange.exchange_symbol(pair, "spot") for _, pair, _ in watched})
    client = exchange.build_exchange_client(exchange="binance", market_type="spot", api_key="", api_secret="", sandbox=False)
    prices: dict[str, float] = {}
    try:
        for symbol in symbols:
            try:
                ticker = await client.fetch_ticker(symbol)
                last = ticker.get("last") or ticker.get("close")
                if last:
                    prices[symbol] = float(last)
            except Exception as exc:
                logger.warning("stop-limit watch: ticker for %s unavailable (%s)", symbol, type(exc).__name__)
    finally:
        await client.close()

    due = []
    for account_id, pair, trigger in watched:
        price = prices.get(exchange.exchange_symbol(pair, "spot"))
        if price is not None and price <= trigger:  # Spot is long-only: the stop is below the market
            due.append((account_id, price, pair))
    if due:
        logger.info("stop-limit watch: %d position(s) at or through their trigger", len(due))
        slots = asyncio.Semaphore(max(1, settings.max_concurrent_cycles))
        tasks = {asyncio.ensure_future(_recover_one(a, settings, current_price=p, pair=pr, slots=slots)): a for a, p, pr in due}
        await _wait_round(tasks, timeout=settings.cycle_watchdog_seconds, label="stop-limit reconciliation")


async def run_recovery_forever(settings: Settings) -> None:
    """Fast loop (RECOVERY_INTERVAL_SECONDS, default 15s) so an unprotected
    or unresolved live trade is not left waiting for the 5-minute poll. The
    stop-limit price watch rides the same tick, at most once per
    STOP_LIMIT_MONITOR_INTERVAL_SECONDS."""
    last_watch = float("-inf")
    while True:
        await asyncio.sleep(settings.recovery_interval_seconds)
        try:
            await recover_once(settings)
        except Exception:
            logger.exception("unexpected error in recovery loop")
        if time.monotonic() - last_watch >= settings.stop_limit_monitor_interval_seconds:
            last_watch = time.monotonic()
            try:
                await monitor_stop_limits_once(settings)
            except Exception:
                logger.exception("unexpected error in stop-limit watch")


_REMINDER_CHECK_EVERY_SECONDS = 3600.0
_last_reminder_check = 0.0


async def _billing_reminders(settings: Settings) -> None:
    """Designs/03 Stage 3 start: the 3-days-before reminder for subscriptions not renewed by card. Does NOTHING unless
    SUBSCRIPTION_BILLING_ENABLED is on, runs at most hourly (a period is only ever notified once anyway), and can never
    affect a trading cycle: it runs after the round, and every failure is caught here."""
    global _last_reminder_check
    if not settings.subscription_billing_enabled:
        return
    now = time.monotonic()
    if _last_reminder_check and now - _last_reminder_check < _REMINDER_CHECK_EVERY_SECONDS:
        return
    _last_reminder_check = now
    try:
        from .billing.notices import run_reminders_once
        await run_reminders_once(settings)
    except Exception:  # noqa: BLE001
        logger.warning("billing reminder pass failed; it will be tried again later")


_RENEWAL_JOB_EVERY_SECONDS = 3600.0
_RENEWAL_JOB_TIMEOUT_SECONDS = 120.0
_last_renewal_job = 0.0


async def _renewal_reconcile(settings: Settings) -> None:
    """Paystack renewal recovery (billing/renewal_job.py). Does NOTHING unless SUBSCRIPTION_BILLING_ENABLED and PAYSTACK_RENEWAL_RECONCILE are both on; at most hourly; runs after the round with a time limit, and
    every failure is caught here, so it can never delay or affect a trading cycle beyond that limit."""
    global _last_renewal_job
    if not (settings.subscription_billing_enabled and settings.paystack_renewal_reconcile):
        return
    now = time.monotonic()
    if _last_renewal_job and now - _last_renewal_job < _RENEWAL_JOB_EVERY_SECONDS:
        return
    _last_renewal_job = now
    try:
        from .billing.renewal_job import run_once
        await asyncio.wait_for(run_once(settings), timeout=_RENEWAL_JOB_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("billing: outcome=error reason=renewal_job_failed cause=%s", type(exc).__name__)


async def run_poll_forever(settings: Settings) -> None:
    base = settings
    while True:
        settings = effective_settings(base)  # the operator's database settings, read fresh each round (docs/safety/operator_settings.md); no rows = `base`
        try:
            await run_once(settings)
        except Exception:
            logger.exception("unexpected error in scheduler loop")
        await _billing_reminders(settings)
        await _renewal_reconcile(settings)
        await asyncio.sleep(settings.poll_interval_seconds)


async def _supervised(name: str, make_loop) -> None:
    """Run a never-ending loop and restart it if it ever dies with an ordinary
    exception (they already catch their own; this is the last line of defence,
    and it logs - a dead scheduler must never be a silent one)."""
    while True:
        try:
            await make_loop()
        except Exception:
            logger.exception("the scheduler's %s stopped unexpectedly; restarting it in 5s", name)
            await asyncio.sleep(5)
        else:
            logger.error("the scheduler's %s returned unexpectedly; restarting it", name)


async def run_forever(settings: Settings) -> None:
    exchange_target.active(settings)  # start-up check of the EXCHANGE_TAKE_PROFIT refusal table: logs a refusal, never changes a setting
    # Startup reconciliation: before the first poll, bring every live trade
    # in line with Binance. SQLite alone is never trusted after a restart.
    try:
        with lock_watch.startup_probe("recover_once"):
            await recover_once(settings, include_healthy=True)
    except Exception:
        logger.exception("startup reconciliation failed")
    await asyncio.gather(
        _supervised("poll loop", lambda: run_poll_forever(settings)),
        _supervised("recovery loop", lambda: run_recovery_forever(settings)),
    )
