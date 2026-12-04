#!/usr/bin/env python3
"""Owner-run tooling for the ISOLATED bot-level demo of the exchange-held take-profit (docs/safety/exchange_take_profit_demo_plan.md).

Run it yourself, on your own machine, with your own Binance Futures DEMO keys. Claude does not run it and never sees a key.

    python ops/testnet/isolated_demo.py setup        --dir ~/mba-demo/state --pair BNB/USDT --capital 100
    python ops/testnet/isolated_demo.py guard        --dir ~/mba-demo/state
    python ops/testnet/isolated_demo.py run          --dir ~/mba-demo/state 2>&1 | tee ~/mba-demo/state/demo.log
    python ops/testnet/isolated_demo.py force-entry  --dir ~/mba-demo/state [--side long] [--r-pct 0.2]
    python ops/testnet/isolated_demo.py watch        --dir ~/mba-demo/state [--max-minutes 30] [--interval 30]   (prices and the open trade, read only)
    python ops/testnet/isolated_demo.py break        --dir ~/mba-demo/state --role target|stop
    python ops/testnet/isolated_demo.py status       --dir ~/mba-demo/state
    python ops/testnet/isolated_demo.py fill-slots   --dir ~/mba-demo/state --leave 1   (provokes the placement-failure path)
    python ops/testnet/isolated_demo.py meter-summary --dir ~/mba-demo/state
    python ops/testnet/isolated_demo.py weigh        --dir ~/mba-demo/state      (bot stopped)
    python ops/testnet/isolated_demo.py cleanup      --dir ~/mba-demo/state

What this file guarantees (each point is a check in `isolation_problems`, run before every command that touches the app):
  * The state folder carries a marker file this script wrote, and holds its own env file (0600), its own SQLite file and its own lock file. Nothing is read from the live .env, the live database or the live service.
  * The env file may only contain the names in ALLOWED_ENV. Anything else (Telegram, payment, mail, JWT, owner-alert, a different DATABASE_URL) makes every command refuse.
  * The app runs with an environment built ONLY from that file (plus PATH). Variables inherited from the shell are dropped, so a shell that has the live service's variables exported cannot leak them in.
  * The database must carry this script's version number (PRAGMA user_version), hold exactly one customer (an .invalid address), one account, no live credential, and no live-enabled or bot-started flag.
    A live database has none of that, so pointing the script at it refuses.
  * A `.env` file anywhere above the code (python-dotenv would read it) makes every command refuse; PYTHON_DOTENV_DISABLED is set as a second guard.
  * The account carries a PLACEHOLDER notification target (not a chat id), so the bot's main loop processes it (trader.process_account returns at once for an account with no target). `run` replaces the bot's notifier with one that
    only logs "demo notifier: would send <n> characters" and sends nothing, and also turns every Telegram and WhatsApp `send` into the same no-op, so no message can leave the machine. An account made by an older `setup`
    (no target) makes every command refuse: delete the folder and run `setup` again.
Keys: typed at a hidden prompt in `setup` only. Never read from arguments, never printed, never logged, never written in clear. They are stored encrypted with a key generated for THIS folder (the live ENCRYPTION_KEY is never read).
The bot opens no network port. The API server is not started.

What `force-entry` is, in one sentence: it calls the bot's own `lifecycle.open_live_trade` (write-ahead, entry order, fill, stop, target) with a minimum-size position and a tight stop, instead of waiting for a strategy signal.
What it bypasses: the strategy signal and candle checks, risk sizing against capital, the leverage and margin-mode reads and ceilings, the pre-entry protection check, strategy guards and the multi-trade risk cap. It does not bypass the kill switch, the one-trade rule, the signal gate after a take-profit close, or anything from the entry order onward.
Nothing in the bot's code knows about this script.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

MARKER = ".mba-isolated-demo"
ENV_FILE = "demo.env"
DB_FILE = "demo.sqlite3"
LOCK_FILE = "demo.lock"
METER_FILE = "meter.jsonl"
USER_VERSION = 7742001
DEMO_EMAIL = "isolated-demo@example.invalid"
ALLOWED_ENV = frozenset(
    {
        "DATABASE_URL", "ENCRYPTION_KEY", "MBA_BOT_LOCK_FILE", "DEMO_RUNNER", "EXCHANGE_TAKE_PROFIT", "TAKE_PROFIT_MODE", "POLL_INTERVAL_SECONDS", "RECOVERY_INTERVAL_SECONDS", "ENABLED_STRATEGIES",
        "TELEGRAM_BOT_TOKEN",
    }
)
FAKE_TELEGRAM_TOKEN = "isolated-demo-no-telegram"  # the scheduler needs a token to build its notifier; `run` replaces the notifier (install_no_send), so nothing is ever sent
PLACEHOLDER_TARGET = "isolated-demo-no-chat"  # not a Telegram chat id. The main loop skips an account whose target is None (trader.py:96-98), so the account needs a target; the notifier that would use it sends nothing
OLD_FOLDER = "the account has no notification target, so the bot's main loop would skip it (this folder was made by an older `setup`). Delete the folder and run `setup` again"
BOT_PREFIX = "mba"


class Refused(Exception):
    """A guard said no. The message says what to fix. Nothing was sent to the exchange."""


# --- the env file ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def parse_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def env_problems(folder: Path, env: Mapping[str, str]) -> list[str]:
    problems = []
    extra = sorted(set(env) - ALLOWED_ENV)
    if extra:
        problems.append(f"the env file holds names that are not allowed here: {', '.join(extra)}")
    want_db = f"sqlite:///{(folder / DB_FILE).resolve()}"
    if env.get("DATABASE_URL") != want_db:
        problems.append("DATABASE_URL is not this folder's own SQLite file")
    if env.get("MBA_BOT_LOCK_FILE") != str((folder / LOCK_FILE).resolve()):
        problems.append("MBA_BOT_LOCK_FILE is not this folder's own lock file")
    if not env.get("ENCRYPTION_KEY"):
        problems.append("ENCRYPTION_KEY is missing from the env file")
    for k, v in (("DEMO_RUNNER", "true"), ("TAKE_PROFIT_MODE", "off")):
        if env.get(k, "").lower() != v:
            problems.append(f"{k} must be {v} in the env file")
    if env.get("EXCHANGE_TAKE_PROFIT", "").lower() not in ("true", "false"):
        problems.append("EXCHANGE_TAKE_PROFIT must be true or false in the env file (false is for the 'setting switched off' step)")
    if env.get("TELEGRAM_BOT_TOKEN") != FAKE_TELEGRAM_TOKEN:
        problems.append("TELEGRAM_BOT_TOKEN must be the placeholder this script writes (no real bot token here)")
    return problems


def clean_env(env: Mapping[str, str], base: Mapping[str, str]) -> dict[str, str]:
    """The environment the app runs with: only PATH (and HOME, for the interpreter) from the shell, then the env file. Nothing else is inherited."""
    out = {k: base[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH") if k in base}
    out.update(env)
    out["PYTHON_DOTENV_DISABLED"] = "1"
    return out


# --- the guards --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def dotenv_files_above(code_root: Path) -> list[str]:
    """Every `.env` that python-dotenv's search (from the config module's folder, upward) could find."""
    found = []
    here = (code_root / "src" / "mba_bot").resolve()
    for d in [here, *here.parents]:
        f = d / ".env"
        if f.exists():
            found.append(str(f))
    return found


def db_problems(db_path: Path) -> list[str]:
    """Read with the standard library only, so the check does not depend on the app or its settings. A missing file is fine (setup creates it); an existing one must be this script's own."""
    if not db_path.exists():
        return []
    problems = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return ["the database file cannot be opened read-only"]
    try:
        if con.execute("PRAGMA user_version").fetchone()[0] != USER_VERSION:
            return ["the database is not this script's own (its version number is not set). Never point this at a live database."]
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        if "customers" in tables:
            emails = [r[0] for r in con.execute("select email from customers")]
            if emails != [DEMO_EMAIL]:
                problems.append("the database holds a customer other than the isolated demo customer")
        if "api_credentials" in tables and con.execute("select count(*) from api_credentials").fetchone()[0]:
            problems.append("the database holds a live API credential")
        if "trading_accounts" in tables:
            n = con.execute("select count(*) from trading_accounts").fetchone()[0]
            if n > 1:
                problems.append("the database holds more than one account")
            if con.execute("select count(*) from trading_accounts where live_trading_enabled_at is not null or bot_started_at is not null").fetchone()[0]:
                problems.append("an account in the database is live-enabled or bot-started")
            columns = {r[1] for r in con.execute("PRAGMA table_info(trading_accounts)")}
            targets = [r[0] for r in con.execute("select notification_target from trading_accounts")] if "notification_target" in columns else [None] * n
            for target in targets:
                if target is None:
                    problems.append(OLD_FOLDER)
                elif target != PLACEHOLDER_TARGET:
                    problems.append("the account's notification target is not the placeholder this script writes (a real chat id could receive messages). Delete the folder and run `setup` again")
    finally:
        con.close()
    return problems


def isolation_problems(folder: Path, *, code_root: Path = REPO, environ: Mapping[str, str] | None = None, need_env: bool = True) -> list[str]:
    environ = os.environ if environ is None else environ
    problems: list[str] = []
    folder = folder.expanduser()
    if not (folder / MARKER).is_file():
        return [f"{folder} is not a folder created by `setup` (marker file missing)"]
    folder = folder.resolve()
    env_path = folder / ENV_FILE
    if need_env:
        if not env_path.is_file():
            problems.append("the env file is missing")
        else:
            mode = stat.S_IMODE(env_path.stat().st_mode)
            if mode & 0o077:
                problems.append(f"the env file is readable by others (mode {oct(mode)}); run chmod 600")
            problems += env_problems(folder, parse_env(env_path.read_text()))
    problems += db_problems(folder / DB_FILE)
    for f in dotenv_files_above(code_root):
        problems.append(f"a .env file exists above the code ({f}); python-dotenv could read it. Use a clone outside that tree")
    if environ.get("INVOCATION_ID") or environ.get("JOURNAL_STREAM"):
        problems.append("this looks like a systemd service; run it by hand in your own shell")
    return problems


def require_isolation(folder: Path, **kw) -> None:
    problems = isolation_problems(folder, **kw)
    if problems:
        raise Refused("REFUSED:\n  - " + "\n  - ".join(problems))


# --- the meter ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


class Meter:
    """Counts every exchange request by URL PATH (never the query string, which carries the signature), failures, latency and the used-weight header, per minute, to meter.jsonl. Nothing else is recorded."""

    def __init__(self, path: Path, clock=time.time):
        self.path, self.clock = path, clock
        self.minute: int | None = None
        self.rows: list[tuple[str, bool, float, int | None, str | None]] = []  # (path, ok, ms, weight, failure "<ClassName>:<code>" or None)

    CODE_RE = re.compile(r'"code"\s*:\s*(-?\d{1,6})')
    CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")

    @classmethod
    def failure_label(cls, exc: BaseException | None) -> str | None:
        """For a failed request ONLY the exception class name and the Binance error code. ccxt carries the code in its text as JSON ({"code":-2011,"msg":"..."}): the integer is taken out with a regular expression and the text is thrown away
        (it can hold the message, parameters or a query string). A class name that is not a plain identifier is recorded as 'Exception'. No text of the exception is ever kept."""
        if exc is None:
            return None
        name = type(exc).__name__
        name = name if cls.CLASS_RE.match(name) else "Exception"
        m = cls.CODE_RE.search(str(exc))
        return f"{name}:{int(m.group(1))}" if m else f"{name}:none"

    @staticmethod
    def weight_of(headers) -> int | None:
        for k, v in (headers or {}).items():
            if "used-weight" in str(k).lower() and "1m" in str(k).lower():
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
        return None

    def record(self, url: str, ok: bool, ms: float, headers, exc: BaseException | None = None) -> None:
        m = int(self.clock() // 60)
        if self.minute is not None and m != self.minute:
            self.flush()
        self.minute = m
        self.rows.append((re.sub(r"^https?://[^/]+", "", str(url)).split("?")[0], ok, ms, self.weight_of(headers), None if ok else self.failure_label(exc) or "Exception:none"))

    def flush(self) -> None:
        if not self.rows or self.minute is None:
            return
        by_path: dict[str, dict] = {}
        for p, ok, ms, w, why in self.rows:
            d = by_path.setdefault(p, {"n": 0, "failed": 0, "ms": [], "weight_seen": [], "errors": {}})
            d["n"] += 1
            d["failed"] += 0 if ok else 1
            if why is not None:
                d["errors"][why] = d["errors"].get(why, 0) + 1
            d["ms"].append(ms)
            if w is not None:
                d["weight_seen"].append(w)
        line = {
            "minute_utc": datetime.fromtimestamp(self.minute * 60, timezone.utc).strftime("%Y-%m-%d %H:%M"),
            "requests": sum(d["n"] for d in by_path.values()),
            "failed": sum(d["failed"] for d in by_path.values()),
            "max_used_weight_1m": max([r[3] for r in self.rows if r[3] is not None], default=None),
            "by_path": {p: {"n": d["n"], "failed": d["failed"], "median_ms": round(sorted(d["ms"])[len(d["ms"]) // 2]), "max_ms": round(max(d["ms"])), **({"errors": d["errors"]} if d["errors"] else {})} for p, d in by_path.items()},
        }
        with open(self.path, "a") as f:
            f.write(json.dumps(line) + "\n")
        self.rows = []

    def wrap(self, client):
        orig = client.fetch
        meter = self

        async def counted(url, method="GET", headers=None, body=None):
            t0 = time.perf_counter()
            ok, failure = False, None
            try:
                result = await orig(url, method, headers, body)
                ok = True
                return result
            except BaseException as exc:
                failure = exc  # only its class name and Binance code are kept (Meter.failure_label)
                raise
            finally:
                meter.record(url, ok, (time.perf_counter() - t0) * 1000, getattr(client, "last_response_headers", None), failure)

        client.fetch = counted
        return client


# --- commands on the exchange (all take an explicit client, so tests can use a fake) ---------------------------------------------------------------------------------------------------------


class _NoNotifier:
    async def send(self, target, message):  # used by force-entry only; nothing is ever sent
        return None


def install_no_send(setter=setattr) -> None:
    """Make it impossible for the bot process to send a message. Three layers, none of them an edit to a bot module:
    1. `scheduler.build_notifier` (the one place the scheduler builds a notifier, scheduler.py:107) returns a notifier that logs "demo notifier: would send <n> characters" and sends nothing;
    2. `TelegramNotifier.send` and `WhatsAppNotifier.send` are replaced by the same no-op, so a notifier built anywhere else (strategy_guards.alert_owner, billing notices) cannot reach the network either;
    3. the env file allows no owner-alert chat, and the Telegram token must be the placeholder (isolation_problems).
    `setter` is `setattr` in `run`; a test passes monkeypatch.setattr so everything is undone afterwards."""
    import logging

    from mba_bot import scheduler
    from mba_bot.notifications import Notifier, telegram, whatsapp

    log = logging.getLogger("isolated_demo")

    async def would_send(self, target, message):
        log.info("demo notifier: would send %d characters", len(str(message)))
        return None

    class NoSendNotifier(Notifier):
        async def send(self, target, message):
            return await would_send(self, target, message)

    setter(scheduler, "build_notifier", lambda channel, **kw: NoSendNotifier())
    setter(telegram.TelegramNotifier, "send", would_send)
    setter(whatsapp.WhatsAppNotifier, "send", would_send)


def resolved_mode(account, settings, now=None) -> str:
    """The trading mode `trader.process_account` resolves for this account right now ("demo", "paper" or "live"): the same call as trader.py:110-119 (resolve_trading_mode with is_entitled and demo.available)."""
    from mba_bot import demo as demo_module
    from mba_bot.billing.entitlement import is_entitled
    from mba_bot.onboarding import resolve_trading_mode

    now = now or datetime.now(timezone.utc)
    state = resolve_trading_mode(
        trial_ends_at=account.trial_ends_at, live_bypass_accepted_at=account.live_bypass_accepted_at, has_paid=is_entitled(account.customer, settings=settings, now=now),
        live_trading_enabled_at=account.live_trading_enabled_at, has_mainnet_credential=account.has_mainnet_credential, bot_started_at=account.bot_started_at, now=now,
        demo_enabled=demo_module.available(account, settings),
    )
    return state.mode.value


def scan_age_seconds(account, now=None) -> float | None:
    """Seconds since the main loop last started a cycle for this account (trader.py:107 sets last_scanned_at), or None when it never has."""
    if account.last_scanned_at is None:
        return None
    seen = account.last_scanned_at if account.last_scanned_at.tzinfo else account.last_scanned_at.replace(tzinfo=timezone.utc)
    return round(((now or datetime.now(timezone.utc)) - seen).total_seconds(), 1)


def status_banner(mode: str, age: float | None, poll_seconds: float) -> tuple[list[str], bool]:
    """The lines `status` prints first, and whether the account is in demo mode (False makes `status` exit 1)."""
    lines = []
    demo = mode == "demo"
    if demo:
        lines.append("MODE: DEMO (the account resolves to demo mode).")
    else:
        lines.append(f"!!! MODE: {mode.upper()}, NOT DEMO. THIS ACCOUNT IS NOT IN DEMO MODE. DO NOT RUN force-entry. Stop the bot and run `guard`. !!!")
    if age is None:
        lines.append("MAIN LOOP: this account has never been processed by the main loop (last_scanned_at is empty). Is `run` going? An account with no notification target is skipped.")
    elif age > 3 * poll_seconds:
        lines.append(f"MAIN LOOP: last scanned {age:.0f} s ago, more than 3 poll intervals ({poll_seconds:.0f} s each). The bot may be stopped (fine for weigh) or the main loop is stuck.")
    else:
        lines.append(f"MAIN LOOP: last scanned {age:.0f} s ago (poll interval {poll_seconds:.0f} s): it is processing this account.")
    return lines, demo


def _min_qty(venue, price: float) -> float:
    import math

    rules = venue._require_ready()
    floor_qty = max(rules.min_qty, rules.market_min_qty, (rules.min_notional or 0.0) * 1.25 / price)
    return float(f"{math.ceil(floor_qty / rules.step - 1e-9) * rules.step:.12g}")


async def force_entry(session, account, client, settings, *, side: str = "long", r_pct: float = 0.2, now=None):
    """One entry through the bot's own open path. Refuses unless the account is the isolated demo account."""
    from mba_bot import lifecycle
    from mba_bot.db import list_open_trades
    from mba_bot.venue import build_venue

    if account.live_trading_enabled_at is not None or account.bot_started_at is not None or account.credential is not None:
        raise Refused("REFUSED: this account is live-enabled or holds a live credential")
    if account.demo_enabled_at is None or account.demo_credential is None:
        raise Refused("REFUSED: this is not a demo account with demo keys")
    if account.market_type != "futures":
        raise Refused("REFUSED: the exchange-held take-profit is a Futures feature")
    if not (settings.demo_runner and settings.exchange_take_profit):
        raise Refused("REFUSED: DEMO_RUNNER and EXCHANGE_TAKE_PROFIT must both be on")
    if list_open_trades(session, account.id):
        raise Refused("REFUSED: the account already has an open trade")
    venue = build_venue(client, market_type="futures", pair=account.pair, entries_allowed=True)
    await venue.prepare()
    if abs(await venue.signed_position()) > 0:
        raise Refused("REFUSED: there is already a position on this symbol")
    if await venue.list_open_bot_orders():
        raise Refused("REFUSED: bot orders already rest on this symbol; run cleanup first")
    price = float((await client.fetch_ticker(venue.symbol))["last"])
    stop = price * (1 - r_pct / 100) if side == "long" else price * (1 + r_pct / 100)
    qty = venue.plan_entry_quantity(_min_qty(venue, price), entry_price=price, stop_price=stop, side=side)
    if qty <= 0:
        raise Refused("REFUSED: the minimum size does not satisfy the exchange filters at this price")
    ctx = lifecycle.LiveContext(session=session, account=account, venue=venue, settings=settings, notifier=_NoNotifier(), now=now or datetime.now(timezone.utc), is_demo=True)
    return await lifecycle.open_live_trade(ctx, side=side, quantity=qty, signal_price=price, stop_price=stop, risk_text="forced demo entry", pair=account.pair)


async def weigh(client, venue, symbol: str, *, n: int = 8, gap: float = 1.5, sleep=asyncio.sleep) -> dict:
    """The used-weight change per call of the two reads the 15 second check makes (the open-orders call and the position read), one after the other, with the bot STOPPED so nothing else moves the counter."""
    def used():
        for k, v in (getattr(client, "last_response_headers", None) or {}).items():
            if "used-weight" in str(k).lower() and "1m" in str(k).lower():
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
        return None

    out: dict[str, dict] = {}
    for name, call in (("open_orders_call", lambda: client.fetch_open_orders(symbol, None, None, {"trigger": True})), ("position_read", venue.signed_position)):
        deltas, ms, failed = [], [], 0
        for _ in range(n):
            before = used()
            t0 = time.perf_counter()
            try:
                await call()
            except Exception:  # noqa: BLE001
                failed += 1
            ms.append((time.perf_counter() - t0) * 1000)
            after = used()
            if before is not None and after is not None and after >= before:
                deltas.append(after - before)
            await sleep(gap)
        out[name] = {"calls": n, "failed": failed, "median_ms": round(sorted(ms)[len(ms) // 2]), "weight_per_call_min": min(deltas) if deltas else None, "weight_per_call_max": max(deltas) if deltas else None}
    wmax = [out[k]["weight_per_call_max"] for k in out]
    out["check_every_15s"] = {"requests_per_minute": 8, "weight_per_minute_max": (sum(wmax) * 4 if None not in wmax else None)}
    return out


async def _resting(client, symbol: str) -> list[dict]:
    rows = await client.fetch_open_orders(symbol, None, None, {"trigger": True})
    out = []
    for o in rows or []:
        cid = str(o.get("clientOrderId") or "")
        if not cid.startswith(BOT_PREFIX):
            continue
        info = o.get("info") or {}
        role = "target" if re.search(r"g\d+$", cid) else "stop" if re.search(r"s\d+$", cid) else "other"
        out.append({"cid": cid, "role": role, "type": str(info.get("orderType") or o.get("type") or ""), "close": str(info.get("closePosition")).lower() == "true", "wt": info.get("workingType"), "trigger": o.get("triggerPrice") or o.get("stopPrice")})
    return out


async def break_order(client, symbol: str, role: str, *, sleep=asyncio.sleep, clock=time.monotonic, timeout: float = 600.0) -> dict:
    """Cancel the bot's resting stop or target on the exchange and time how long the bot takes to put a new one back (a different client id). Demo only."""
    before = [r for r in await _resting(client, symbol) if r["role"] == role]
    if len(before) != 1:
        raise Refused(f"REFUSED: expected exactly one resting {role}, found {len(before)}")
    old = before[0]["cid"]
    t0 = clock()
    await client.cancel_order(old, symbol, {"clientOrderId": old, "trigger": True})
    while clock() - t0 < timeout:
        await sleep(1.0)
        now_rows = [r for r in await _resting(client, symbol) if r["role"] == role and r["cid"] != old]
        if now_rows:
            return {"role": role, "repaired": True, "seconds": round(clock() - t0, 1), "old_id_tail": old[-6:], "new_id_tail": now_rows[0]["cid"][-6:]}
    return {"role": role, "repaired": False, "seconds": round(clock() - t0, 1), "old_id_tail": old[-6:], "new_id_tail": None}


FILL_PREFIX = "chkfill"


async def fill_slots(client, symbol: str, qty: float, *, cap: int = 150, leave: int = 1, away_pct: float = 35.0) -> dict:
    """DEMO ONLY. Provokes the placement-failure path: places conditional orders that are NOT the bot's (prefix chkfill, minimum size, a trigger far below the price so it cannot fire) until Binance refuses one, then cancels
    `leave` of them so exactly that many slots are free. The bot's stop then takes the free slot and its target is refused (the slot-limit path). If no refusal comes within `cap` orders, every filler is cancelled again and
    the path cannot be provoked this way. A filler that did fire would open a small demo position; `cleanup` closes it."""
    from mba_bot import venue as venue_mod

    price = float((await client.fetch_ticker(symbol))["last"])
    trigger = float(f"{price * (1 - away_pct / 100):.6g}")
    placed: list[str] = []
    refusal = None
    for i in range(cap):
        cid = f"{FILL_PREFIX}{int(time.time() * 1000) % 10**9}x{i}"
        try:
            await client.create_order(symbol, "market", "sell", qty, None, {"stopLossPrice": trigger, "workingType": "MARK_PRICE", "clientOrderId": cid})
            placed.append(cid)
        except Exception as exc:  # noqa: BLE001
            info = venue_mod.exchange_error_info(exc)
            refusal = f"class={info['error_class']} code={info['code']} message={info['msg']!r}"
            break
    free = placed[-leave:] if refusal else placed
    freed = 0
    for cid in free:
        try:
            await client.cancel_order(cid, symbol, {"clientOrderId": cid, "trigger": True})
            freed += 1
        except Exception:  # noqa: BLE001
            pass
    return {"placed": len(placed), "refusal": refusal, "freed": freed, "resting_fillers": len(placed) - freed}


async def cancel_fillers(client, symbol: str) -> int:
    n = 0
    for o in await client.fetch_open_orders(symbol, None, None, {"trigger": True}) or []:
        cid = str(o.get("clientOrderId") or "")
        if cid.startswith(FILL_PREFIX):
            try:
                await client.cancel_order(cid, symbol, {"clientOrderId": cid, "trigger": True})
                n += 1
            except Exception:  # noqa: BLE001
                pass
    return n


def summarize_meter(path: Path) -> dict:
    """Totals from meter.jsonl: requests, failures, the highest used-weight seen in any minute, and per path the requests per minute."""
    rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []
    if not rows:
        return {"minutes": 0}
    by_path: dict[str, dict] = {}
    for r in rows:
        for p, d in r["by_path"].items():
            t = by_path.setdefault(p, {"requests": 0, "failed": 0, "max_median_ms": 0, "errors": {}})
            t["requests"] += d["n"]
            t["failed"] += d["failed"]
            for key, count in (d.get("errors") or {}).items():
                t["errors"][key] = t["errors"].get(key, 0) + count
            t["max_median_ms"] = max(t["max_median_ms"], d["median_ms"])
    n = len(rows)
    for t in by_path.values():
        t["per_minute"] = round(t["requests"] / n, 2)
        if not t["errors"]:
            del t["errors"]
    failures = sorted(({"path": p, "error": key, "count": c} for p, t in by_path.items() for key, c in t.get("errors", {}).items()), key=lambda f: (-f["count"], f["path"], f["error"]))
    return {"minutes": n, "failures_by_path_and_code": failures, "requests": sum(r["requests"] for r in rows), "failed": sum(r["failed"] for r in rows), "max_used_weight_1m": max([r["max_used_weight_1m"] for r in rows if r["max_used_weight_1m"] is not None], default=None), "by_path": by_path}


async def cleanup_exchange(client, symbol: str) -> dict:
    """Cancel every bot-prefixed order on the symbol and close the position with a reduce-only market order. Leaves the symbol flat with no bot orders. Non-bot orders are only reported."""
    from mba_bot.venue import build_venue

    await cancel_fillers(client, symbol)
    rows = await _resting(client, symbol)
    plain = await client.fetch_open_orders(symbol)
    ids = [(r["cid"], True) for r in rows] + [(str(o.get("clientOrderId")), False) for o in plain or [] if str(o.get("clientOrderId") or "").startswith(BOT_PREFIX)]
    for cid, cond in ids:
        try:
            await client.cancel_order(cid, symbol, {"clientOrderId": cid, **({"trigger": True} if cond else {})})
        except Exception:  # noqa: BLE001
            pass
    venue = build_venue(client, market_type="futures", pair=symbol.split(":")[0], entries_allowed=False)
    await venue.prepare(managing=True)
    pos = await venue.signed_position()
    if abs(pos) > 0:
        await client.create_order(symbol, "market", "sell" if pos > 0 else "buy", abs(pos), None, {"reduceOnly": True, "clientOrderId": f"{BOT_PREFIX}cleanup{int(time.time())}"})
        await asyncio.sleep(1.0)
    left_orders = await _resting(client, symbol)
    left_pos = abs(await venue.signed_position())
    foreign = [o for o in await client.fetch_open_orders(symbol) or [] if not str(o.get("clientOrderId") or "").startswith(BOT_PREFIX)]
    return {"bot_orders_left": len(left_orders), "position_left": left_pos, "non_bot_orders_on_symbol": len(foreign)}


def _display_number(value, places: int = 8):
    """A number for display: rounded to `places` decimals (float noise such as 0.30000000000000004 or 7.999999999999999 goes away) and negative zero shown as 0.0. None stays None."""
    if value is None:
        return None
    rounded = round(float(value), places)
    return 0.0 if rounded == 0 else rounded


def trade_rows(session) -> list[dict]:
    """The demo trades as percent and R only (no balances)."""
    from sqlalchemy import select

    from mba_bot.models import Trade

    out = []
    for t in session.scalars(select(Trade).order_by(Trade.opened_at)).all():
        r = None
        shown_exit = _display_number(t.exit_price)  # display only: what is stored in the database is not changed
        if t.exit_price is not None and t.initial_stop_price and t.entry_price != t.initial_stop_price:
            risk = abs(t.entry_price - t.initial_stop_price)
            move = (t.exit_price - t.entry_price) if t.side == "long" else (t.entry_price - t.exit_price)
            r = round(move / risk, 2)
        out.append(
            {
                "id": str(t.id)[:8], "side": t.side, "status": t.status, "close_reason": t.close_reason, "protection": t.protection_status, "entry": t.entry_price, "initial_stop": t.initial_stop_price, "stop_now": t.stop_loss_price,
                "target": t.target_price, "target_seq": t.target_seq, "target_state": t.target_state, "target_fails": t.target_fails, "exit": shown_exit, "r_multiple": _display_number(r), "opened_at": str(t.opened_at), "closed_at": str(t.closed_at),
            }
        )
    return out


# --- the command line ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def _apply_clean_env(folder: Path) -> None:
    env = parse_env((folder / ENV_FILE).read_text())
    new = clean_env(env, os.environ)
    os.environ.clear()
    os.environ.update(new)


def _open_db():
    from mba_bot.config import load_settings
    from mba_bot.db import init_db

    settings = load_settings()
    init_db(settings.database_url)
    return settings


def _demo_client(account, settings):
    from mba_bot import demo, exchange

    key, secret = demo.credentials(account, settings)
    if key is None:
        raise Refused("REFUSED: no demo keys on file")
    return exchange.build_exchange_client(exchange="binance", market_type="futures", api_key=key, api_secret=secret, sandbox=True)


def _the_account(session):
    from sqlalchemy import select

    from mba_bot.models import TradingAccount

    account = session.scalars(select(TradingAccount)).first()
    if account is None:
        raise Refused("REFUSED: no account in the isolated database; run setup")
    return account


def cmd_setup(args) -> int:
    folder = Path(args.dir).expanduser()
    if folder.exists() and any(folder.iterdir()) and not (folder / MARKER).exists():
        raise Refused(f"REFUSED: {folder} exists, is not empty and was not made by this script")
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    (folder / MARKER).write_text("isolated demo state; created by ops/testnet/isolated_demo.py\n")
    env_path = folder / ENV_FILE
    if not env_path.exists():
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        from mba_bot.crypto_utils import generate_key

        folder = folder.resolve()
        lines = {
            "DATABASE_URL": f"sqlite:///{folder / DB_FILE}", "MBA_BOT_LOCK_FILE": str(folder / LOCK_FILE), "ENCRYPTION_KEY": generate_key(), "DEMO_RUNNER": "true", "EXCHANGE_TAKE_PROFIT": "true", "TAKE_PROFIT_MODE": "off",
            "POLL_INTERVAL_SECONDS": str(args.poll_seconds), "RECOVERY_INTERVAL_SECONDS": "15", "ENABLED_STRATEGIES": "ema", "TELEGRAM_BOT_TOKEN": FAKE_TELEGRAM_TOKEN,
        }
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("".join(f"{k}={v}\n" for k, v in lines.items()))
    folder = folder.resolve()
    require_isolation(folder)
    _apply_clean_env(folder)
    settings = _open_db()
    from mba_bot import exchange
    from mba_bot.api.security import hash_password
    from mba_bot.botcode import assign_unique_bot_code
    from mba_bot.crypto_utils import encrypt
    from mba_bot.db import session_scope
    from mba_bot.models import Customer, DemoCredential, TradingAccount
    from mba_bot.onboarding import start_trial

    if args.pair not in ("BTC/USDT", "ETH/USDT", "BNB/USDT", "XRP/USDT"):
        raise Refused("REFUSED: pick one of BTC/USDT, ETH/USDT, BNB/USDT, XRP/USDT")
    print("Type the Binance Futures DEMO key and secret (nothing is echoed). They go straight into this folder's encrypted database.")
    key = getpass.getpass("Demo API key: ").strip()
    secret = getpass.getpass("Demo API secret: ").strip()
    if not key or not secret:
        raise Refused("REFUSED: no key entered; nothing was stored")

    async def accepted() -> bool:
        client = None
        try:
            client = exchange.build_exchange_client(exchange="binance", market_type="futures", api_key=key, api_secret=secret, sandbox=True)
            await client.fetch_balance()
            return True
        except Exception:  # noqa: BLE001
            return False
        finally:
            if client is not None:
                await client.close()

    if not asyncio.run(accepted()):
        raise Refused("REFUSED: Binance did not accept these keys on the DEMO system. Nothing was stored.")
    with session_scope() as session:
        if session.query(Customer).count():
            raise Refused("REFUSED: the isolated database already has its account; delete the folder to start over")
        c = Customer(email=DEMO_EMAIL, password_hash=hash_password(os.urandom(24).hex()), has_paid=True)
        session.add(c)
        session.flush()
        a = TradingAccount(
            customer_id=c.id, bot_code=assign_unique_bot_code(session), pair=args.pair, market_type="futures", notification_channel="telegram", notification_target=PLACEHOLDER_TARGET,
            trial_ends_at=start_trial(trial_days=7), allocated_capital=args.capital, demo_enabled_at=datetime.now(timezone.utc),
        )
        session.add(a)
        session.flush()
        session.add(DemoCredential(account_id=a.id, encrypted_api_key=encrypt(key, key=settings.encryption_key), encrypted_api_secret=encrypt(secret, key=settings.encryption_key)))
    del key, secret
    con = sqlite3.connect(folder / DB_FILE)
    con.execute(f"PRAGMA user_version = {USER_VERSION}")
    con.close()
    require_isolation(folder)
    print(f"Isolated demo account ready in {folder}. Run `guard`, then `run`.")
    return 0


def import_origin(code_root: Path = REPO) -> tuple[str | None, bool]:
    """Where `import mba_bot` would come from (found, not imported) and whether that is this clone's own `src`. The scripts put the clone's `src` first (the sys.path.insert at the top); this proves it on the machine that runs them."""
    import importlib.util

    spec = importlib.util.find_spec("mba_bot")
    origin = getattr(spec, "origin", None) if spec else None
    return origin, bool(origin) and Path(origin).resolve().is_relative_to((code_root / "src").resolve())


def cmd_guard(args) -> int:
    problems = isolation_problems(Path(args.dir))
    origin, own = import_origin()
    if not own:
        problems.append(f"the bot would be imported from {origin}, not from this clone's src ({REPO / 'src'}). Run this from the clone with the interpreter described in the plan's run sheet")
    if problems:
        print("NOT SAFE TO RUN:\n  - " + "\n  - ".join(problems))
        return 1
    print("PASS: marker, env file (0600, allowed names only), own database with the placeholder notification target, no live credential or flag, no .env above the code, not a systemd service.")
    print(f"mba_bot is imported from {origin}")
    return 0


def cmd_run(args) -> int:
    folder = Path(args.dir).expanduser().resolve()
    require_isolation(folder)
    _apply_clean_env(folder)
    from mba_bot import exchange, main

    install_no_send()  # the notifier only logs; no Telegram or WhatsApp message can leave this machine
    meter = Meter(folder / METER_FILE)
    real = exchange.build_exchange_client
    exchange.build_exchange_client = lambda **kw: meter.wrap(real(**kw))  # counts requests; changes nothing the bot does
    import atexit

    atexit.register(meter.flush)
    print(f"Running the isolated demo bot. State: {folder}. Stop with Ctrl-C. Meter: {folder / METER_FILE}. Messages are replaced by log lines 'demo notifier: would send <n> characters'.")
    main.main()
    return 0


def _with_account(args, fn):
    folder = Path(args.dir).expanduser().resolve()
    require_isolation(folder)
    _apply_clean_env(folder)
    settings = _open_db()
    from mba_bot.db import session_scope

    async def go():
        with session_scope(autoflush=False) as session:
            account = _the_account(session)
            client = _demo_client(account, settings)
            try:
                return await fn(session, account, client, settings)
            finally:
                await client.close()

    return asyncio.run(go())


LOG_FILE = "demo.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # the same format `run` logs with (mba_bot.main.configure_logging)


@contextlib.contextmanager
def demo_log_handler(folder: Path):
    """`force-entry` is its own process, so the open path's INFO lines never reach the `run` process's demo.log. For the length of the `with` a file handler for the mba_bot loggers appends to the state folder's demo.log,
    in `run`'s line format; it is removed (and closed) afterwards, and the logger's level is put back."""
    import logging

    handler = logging.FileHandler(folder / LOG_FILE, encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    log = logging.getLogger("mba_bot")
    old_level = log.level
    log.addHandler(handler)
    if log.getEffectiveLevel() > logging.INFO:
        log.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)
        handler.close()


def cmd_force_entry(args) -> int:
    folder = Path(args.dir).expanduser().resolve()

    async def fn(session, account, client, settings):
        trade = await force_entry(session, account, client, settings, side=args.side, r_pct=args.r_pct)
        if trade is None:
            print("The bot declined the entry (an earlier take-profit close in the same candle, or a concurrent trade). Nothing was sent.")
            return 1
        print(f"Entry through the bot's open path: trade {str(trade.id)[:8]} status {trade.status}, target {trade.target_price}, target state {trade.target_state}")
        return 0

    require_isolation(folder)  # before anything is written to the folder
    from mba_bot.log_safety import install_log_safety

    with demo_log_handler(folder):
        install_log_safety()  # every record is redacted at creation, as in `run`
        return _with_account(args, fn)


def _emit(line: str) -> None:
    """One output line, flushed at once. Piped to `tee` (the run sheet does this) Python block-buffers stdout, so without the flush `watch` would print nothing until it ended."""
    print(line, flush=True)


async def watch_loop(session, account, client, *, max_minutes: float, interval: float, sleep=asyncio.sleep, clock=time.monotonic, now=lambda: datetime.now(timezone.utc), out=_emit) -> int:
    """One line per interval: UTC time, last price, mark price, mark minus last (price and percent of price) and, for an open trade, its id, side and how far the last price is from the stop and from the target in R units
    (R = the distance from entry to the initial stop; positive = still short of that level). Public price reads and a read of the demo database only: no order of any kind. Ends when no trade is open (a final line says
    how the watched trade ended) or after `max_minutes`."""
    from mba_bot.db import list_open_trades

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_exchange_target_states import read_mark

    from mba_bot import exchange

    symbol = exchange.exchange_symbol(account.pair, "futures")
    started = clock()
    watched: str | None = None
    while True:
        session.rollback()  # end any read transaction so each poll sees what the bot wrote since the last one
        stamp = now().strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            last = float((await client.fetch_ticker(symbol))["last"])
        except Exception as exc:  # noqa: BLE001
            last = None
            last_text = f"unreadable ({type(exc).__name__})"
        mark, mark_text = await read_mark(client, symbol)
        if last is not None:
            last_text = f"{last:.6g}"
        gap = f"mark-last {mark - last:+.6g} ({(mark - last) / last * 100:+.4f}%)" if (mark is not None and last) else "mark-last n/a"
        open_trades = list_open_trades(session, account.id)
        line = f"{stamp} last {last_text} mark {mark_text if mark is None else f'{mark:.6g}'} {gap}"
        if open_trades:
            t = open_trades[0]
            watched = str(t.id)[:8]
            risk = abs(t.entry_price - (t.initial_stop_price or t.stop_loss_price))
            if last is not None and risk > 0:
                sign = 1 if t.side == "long" else -1
                to_stop = sign * (last - t.stop_loss_price) / risk
                to_target = sign * (t.target_price - last) / risk if t.target_price is not None else None
                line += f" | trade {watched} {t.side} stop {to_stop:+.2f}R away" + (f" target {to_target:+.2f}R away" if to_target is not None else " no target")
            else:
                line += f" | trade {watched} {t.side}"
            out(line)
        else:
            out(line + " | no trade is open")
            if watched is not None:
                row = next((r for r in trade_rows(session) if r["id"] == watched), None)
                if row is not None:
                    out(f"{stamp} trade {watched} closed: close_reason {row['close_reason']} exit {row['exit']} r_multiple {row['r_multiple']}")
            return 0
        if clock() - started >= max_minutes * 60:
            out(f"{stamp} stopped after {max_minutes:g} minute(s); trade {watched} is still open")
            return 0
        await sleep(interval)


def cmd_watch(args) -> int:
    async def fn(session, account, client, settings):
        return await watch_loop(session, account, client, max_minutes=args.max_minutes, interval=args.interval)

    return _with_account(args, fn)


def cmd_break(args) -> int:
    async def fn(session, account, client, settings):
        from mba_bot import exchange

        res = await break_order(client, exchange.exchange_symbol(account.pair, "futures"), args.role)
        print(json.dumps(res))
        return 0 if res["repaired"] else 1

    return _with_account(args, fn)


def cmd_status(args) -> int:
    async def fn(session, account, client, settings):
        from mba_bot import exchange
        from mba_bot.venue import build_venue

        symbol = exchange.exchange_symbol(account.pair, "futures")
        mode, age = resolved_mode(account, settings), scan_age_seconds(account)
        banner, is_demo = status_banner(mode, age, float(settings.poll_interval_seconds))
        print("\n".join(banner))
        venue = build_venue(client, market_type="futures", pair=account.pair)
        await venue.prepare(managing=True)
        print(json.dumps({"mode": mode, "last_scanned_at": str(account.last_scanned_at), "last_scanned_age_seconds": age, "trades": trade_rows(session), "position_size": await venue.signed_position(), "resting": await _resting(client, symbol)}, indent=1, default=str))
        return 0 if is_demo else 1

    return _with_account(args, fn)


def cmd_weigh(args) -> int:
    async def fn(session, account, client, settings):
        from mba_bot import exchange
        from mba_bot.venue import build_venue

        venue = build_venue(client, market_type="futures", pair=account.pair)
        await venue.prepare(managing=True)
        print(json.dumps(await weigh(client, venue, exchange.exchange_symbol(account.pair, "futures"), n=args.n), indent=1))
        return 0

    return _with_account(args, fn)


def cmd_fill_slots(args) -> int:
    async def fn(session, account, client, settings):
        from mba_bot import exchange
        from mba_bot.venue import build_venue

        venue = build_venue(client, market_type="futures", pair=account.pair)
        await venue.prepare(managing=True)
        if abs(await venue.signed_position()) > 0 or await venue.list_open_bot_orders():
            raise Refused("REFUSED: run this on a flat symbol with no bot orders")
        price = float((await client.fetch_ticker(venue.symbol))["last"])
        res = await fill_slots(client, exchange.exchange_symbol(account.pair, "futures"), _min_qty(venue, price), cap=args.cap, leave=args.leave)
        print(json.dumps(res))
        return 0 if res["refusal"] else 1

    return _with_account(args, fn)


def cmd_meter_summary(args) -> int:
    print(json.dumps(summarize_meter(Path(args.dir).expanduser().resolve() / METER_FILE), indent=1))
    return 0


def cmd_cleanup(args) -> int:
    async def fn(session, account, client, settings):
        from mba_bot import exchange

        if input("This cancels the bot's orders on the symbol and closes the DEMO position. Type yes: ").strip().lower() != "yes":
            print("Nothing done.")
            return 1
        res = await cleanup_exchange(client, exchange.exchange_symbol(account.pair, "futures"))
        print(json.dumps(res))
        return 0 if res["bot_orders_left"] == 0 and res["position_left"] == 0 else 1

    return _with_account(args, fn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Isolated bot-level demo of the exchange-held take-profit. Demo keys only, typed at a hidden prompt in `setup`.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", required=True, help="the isolated state folder (own env file, database, lock file)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("setup", parents=[common])
    p.add_argument("--pair", default="BNB/USDT")
    p.add_argument("--capital", type=float, default=100.0)
    p.add_argument("--poll-seconds", type=int, default=30, help="the main loop's period (the live default is 300)")
    p = sub.add_parser("fill-slots", parents=[common])
    p.add_argument("--cap", type=int, default=150)
    p.add_argument("--leave", type=int, default=1, help="how many conditional slots to leave free for the bot")
    sub.add_parser("meter-summary", parents=[common])
    p = sub.add_parser("weigh", parents=[common])
    p.add_argument("--n", type=int, default=8)
    for name in ("guard", "run", "status", "cleanup"):
        sub.add_parser(name, parents=[common])
    p = sub.add_parser("force-entry", parents=[common])
    p.add_argument("--side", choices=("long", "short"), default="long")
    p.add_argument("--r-pct", type=float, default=0.2, help="stop distance in percent of price; 1R, and so the target distance")
    p = sub.add_parser("watch", parents=[common])
    p.add_argument("--max-minutes", type=float, default=30.0)
    p.add_argument("--interval", type=float, default=30.0, help="seconds between lines")
    p = sub.add_parser("break", parents=[common])
    p.add_argument("--role", choices=("target", "stop"), required=True)
    args = ap.parse_args(argv)
    try:
        return {"setup": cmd_setup, "guard": cmd_guard, "run": cmd_run, "force-entry": cmd_force_entry, "break": cmd_break, "status": cmd_status, "weigh": cmd_weigh, "fill-slots": cmd_fill_slots, "meter-summary": cmd_meter_summary, "watch": cmd_watch, "cleanup": cmd_cleanup}[args.cmd](args)
    except Refused as exc:
        print(exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
