# Lock watch (observation only)

Production runs SQLite with a 15 second busy timeout. When a write waits that long, the line in the log says only that the database was locked, not who held it. This module records who held it.

## What it does

- Hooks the SQLite engine and times every WRITE transaction, from its first INSERT, UPDATE, DELETE or REPLACE to its commit or rollback. A transaction that only reads is not timed.
- When one lasts more than `LOCK_WATCH_SECONDS` (default 3), it logs one WARNING line: the duration, how it ended, and the names of the functions of this package that were running when the transaction started (innermost first, at most six, joined with `<-`). No statement text, no parameters, no ids, no file paths, no secrets.
- At most 20 lines per hour.
- `LOCK_WATCH_SECONDS=0` (or a negative number) switches it off. An unreadable value falls back to 3, so a typo never stops the service from starting.
- At start-up, one INFO line per start-up step (`run_startup_default`, `recover_once`): the wall time of the step, the number of write transactions it made, the total time they held the database and the longest single hold.

Example line: `write transaction held the database for 4.2s (ended by commit; started in reconcile_trade<-reconcile_account<-run_recovery_forever)`.

## Why it is on by default

It changes no statement, no transaction, no timeout and no lock. Every hook body is wrapped so that it cannot raise into the database layer; tests make the clock, the call-site walk, the log call and the counters each fail and show the writes still work. The cost is one string check per statement and one frame walk per write transaction: measured in a scratch benchmark at below the noise of a durable commit (about 1 ms per transaction on this machine, extra cost not measurable above the run-to-run spread of about 50 microseconds).

## Limits

- It names who STARTED a long write transaction, not who was waiting for the lock. The victim of a lock (the writer that timed out) is the one the existing error line already shows.
- The clock starts when the first write statement is issued, before SQLite grants the lock, so the measured time can include the time that statement waited for the lock. Read a line as "this write transaction was open for N seconds".
- Hooks are attached to SQLite engines only.

## The first round after a restart (found in the journal of deploy 10)

What was seen: with three strategies enabled and five accounts, the first scheduler round logged 30 errors, 26 of them `database is locked`, and `5 active account(s), 0 ok, 4 failed`. lock_watch reported eight write transactions of 15.0 s that ended by ROLLBACK, then one of 121.4 s that ended by commit, started in the ledger's retention delete. The next round was clean. A trade was open and protected throughout; no stop was ever at risk.

Cause, from the code:
1. The ledger deletes rows older than the keep days once per UTC day per process, so the first ledger write after every restart does it. It ran `session.execute(delete(...))` on the writing account's own session. A statement executed on a session takes SQLite's write lock at once (`autoflush=False` only stops implicit flushes), and the cycle's session commits only at its end, so that account's write transaction stayed open across every candle read that followed: three strategies on several pairs, which is why EMA-only deploys never showed it.
2. Any other cycle's first write (the heartbeat `last_scanned_at` commit, a ledger flush, a trade checkpoint) then waits in sqlite's busy handler. That wait is SYNCHRONOUS: it freezes the whole event loop, so the holder cannot resume to release the lock. Each waiter ends after the busy timeout (15 s) with `database is locked`.
3. The eight "held 15.0 s ended by ROLLBACK" lines are those waiters: lock_watch starts its clock at the first write statement, before sqlite starts waiting. Eight waits of 15 s are the 121 s of the one real holder (8 x 15 = 120): the loop was frozen for that long in total.
4. Each failed cycle rolls back and `_persist_cycle_failure` writes the failure on a fresh session, which waits again on the same lock (another 15 s): this is how 4 failed accounts produced 26 locked errors.

Fix: the retention delete is now `opportunity.prune_due`, called by `scheduler.run_once` before any cycle starts, on its own session, in batches of 500 rows (at most 10 per day), each batch committed at once, with no await in it. Nothing on the trading path prunes. Two other places that took the write lock with a flush and then awaited an exchange read or an alert (the Spot equity reading, the foreign-order check, the daily-loss sample and pause, the total-loss stop) now commit before the await. Unchanged: the 3 s lock_watch WARNING, ledger rows being observation only and never able to fail a cycle, and every trade-management path.

Test: `tests/test_first_cycle_lock.py` (real SQLite file in WAL mode, a short busy timeout, a slow fake exchange, five accounts, three strategies, a restart-day prune) fails on the old code with `1 ok, 4 failed` and `database is locked`, and passes now. The same file carries a probe that fails any exchange call made while any connection has an open write transaction.
