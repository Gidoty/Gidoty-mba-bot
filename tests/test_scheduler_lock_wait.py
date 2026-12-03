"""The main round waits a short time for an account whose lock the recovery check holds, instead of skipping it at once (scheduler.LOCK_WAIT_SECONDS).

PROVES: a lock released inside the wait lets the round run with no warning (one INFO line); a lock held past the wait skips the account with the OLD warning text and the old skipped count; the wait is inside the account's own
task (another account starts at once); a cancellation during the wait releases cleanly; the wait stays well below the round watchdog.
DOES NOT PROVE: how long a real recovery pass holds the lock."""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from helpers_live import FakeNotifier, make_settings, spot_client  # noqa: E402
from test_scheduler_concurrency import PAPER_KEYS, QUIET_OHLCV, _paper, _use, _wrap_process_account, db  # noqa: E402,F401

from mba_bot import scheduler  # noqa: E402

SKIP_TEXT = "its previous cycle is still running, skipping this round"


def _setup(monkeypatch, *, accounts=1, wait=3.0):
    monkeypatch.setattr(scheduler, "LOCK_WAIT_SECONDS", wait)
    settings = make_settings(**PAPER_KEYS)
    _use(monkeypatch, spot_client(ohlcv=QUIET_OHLCV))
    ids = [_paper(settings, f"acct{i}@example.com") for i in range(accounts)]
    started: dict[str, float] = {}

    return settings, ids, started


def _track(monkeypatch, ids, started):
    real = scheduler.process_account

    async def wrapper(session, account, settings, notifier):
        started[account.id] = time.monotonic()
        return await real(session, account, settings, notifier)

    monkeypatch.setattr(scheduler, "process_account", wrapper)


def test_a_lock_released_inside_the_wait_lets_the_round_run_without_a_warning(db, monkeypatch, caplog):
    settings, (acct,), started = _setup(monkeypatch)
    _track(monkeypatch, [acct], started)
    caplog.set_level(logging.INFO)

    async def go():
        lock = scheduler._lock_for(acct)
        await lock.acquire()
        t0 = time.monotonic()
        asyncio.get_running_loop().call_later(0.4, lock.release)
        await scheduler.run_once(settings)
        return t0

    t0 = asyncio.run(go())
    assert acct in started and started[acct] - t0 >= 0.35  # it waited for the release, then ran
    assert SKIP_TEXT not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and acct in r.getMessage()]
    waited = [r for r in caplog.records if "waited" in r.getMessage() and "then ran this round" in r.getMessage()]
    assert len(waited) == 1 and waited[0].levelno == logging.INFO
    assert "0 skipped" in caplog.text


def test_a_lock_held_longer_than_the_wait_skips_with_the_old_text_and_count(db, monkeypatch, caplog):
    settings, (acct,), started = _setup(monkeypatch, wait=0.3)
    _track(monkeypatch, [acct], started)
    caplog.set_level(logging.INFO)

    async def go():
        lock = scheduler._lock_for(acct)
        await lock.acquire()
        try:
            await scheduler.run_once(settings)
        finally:
            lock.release()

    asyncio.run(go())
    assert acct not in started
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and SKIP_TEXT in r.getMessage()]
    assert warnings == [f"account {acct}: {SKIP_TEXT}"]
    assert "1 skipped" in caplog.text


def test_another_account_starts_at_once_while_one_account_waits(db, monkeypatch):
    settings, (locked, free), started = _setup(monkeypatch, accounts=2, wait=2.0)
    _track(monkeypatch, [locked, free], started)

    async def go():
        lock = scheduler._lock_for(locked)
        await lock.acquire()
        t0 = time.monotonic()
        asyncio.get_running_loop().call_later(1.0, lock.release)
        await scheduler.run_once(settings)
        return t0

    t0 = asyncio.run(go())
    assert started[free] - t0 < 0.5  # not delayed by the other account's wait
    assert started[locked] - t0 >= 0.95  # the waiting account ran once the lock was free


def test_cancellation_during_the_wait_releases_cleanly(db, monkeypatch):
    settings, (acct,), started = _setup(monkeypatch, wait=5.0)
    _track(monkeypatch, [acct], started)

    async def go():
        lock = scheduler._lock_for(acct)
        await lock.acquire()
        task = asyncio.ensure_future(scheduler._run_one_after_wait(acct, settings, asyncio.Semaphore(1)))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not any(not w.cancelled() for w in (lock._waiters or []))  # no waiter left behind
        lock.release()
        # the lock is free again and usable straight away
        await asyncio.wait_for(lock.acquire(), timeout=1.0)
        lock.release()
        return lock.locked()

    assert asyncio.run(go()) is False
    assert acct not in started


def test_the_wait_stays_well_below_the_round_watchdog():
    default = make_settings().cycle_watchdog_seconds
    assert default == 120
    assert scheduler.LOCK_WAIT_SECONDS <= default / 4
    assert scheduler.lock_wait_seconds(make_settings()) == scheduler.LOCK_WAIT_SECONDS
    assert scheduler.lock_wait_seconds(make_settings(cycle_watchdog_seconds=1)) == 0.25  # a short watchdog shortens the wait
    assert all(scheduler.lock_wait_seconds(make_settings(cycle_watchdog_seconds=w)) <= w / 4 for w in (1, 5, 30, 120, 600))
