"""ops/testnet/isolated_demo.py: the isolation guards and the exchange-side commands, driven here against the FAKE exchange and temporary folders only.

PROVES: every guard refuses what it must (a folder without the marker, a loose env file, a foreign name in the env file, a database that is not the script's own, a database with a live credential, a live-enabled
account, a `.env` above the code, a systemd service); the app environment is built only from the env file; the meter records paths without query strings; force_entry goes through the bot's open path and
yields a stop and a target, and refuses a live-looking account, an existing position, resting bot orders and the setting being off; break times the repair; cleanup leaves the symbol flat.
DOES NOT PROVE: anything about Binance, and nothing about the interactive `setup` prompt. The script is for the owner to run on the demo system."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from helpers_live import futures_client, make_settings, new_account
from test_live_donchian import db  # noqa: F401  (the database fixture)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "testnet"))
import isolated_demo as iso  # noqa: E402

from mba_bot.crypto_utils import encrypt  # noqa: E402
from mba_bot.db import session_scope  # noqa: E402
from mba_bot.models import ApiCredential, DemoCredential, TradingAccount  # noqa: E402


def make_folder(tmp_path, **env_over):
    folder = tmp_path / "state"
    folder.mkdir()
    (folder / iso.MARKER).write_text("x")
    env = {
        "DATABASE_URL": f"sqlite:///{(folder / iso.DB_FILE).resolve()}", "MBA_BOT_LOCK_FILE": str((folder / iso.LOCK_FILE).resolve()), "ENCRYPTION_KEY": "k", "DEMO_RUNNER": "true", "EXCHANGE_TAKE_PROFIT": "true",
        "TAKE_PROFIT_MODE": "off", "POLL_INTERVAL_SECONDS": "30", "RECOVERY_INTERVAL_SECONDS": "15", "ENABLED_STRATEGIES": "ema", "TELEGRAM_BOT_TOKEN": iso.FAKE_TELEGRAM_TOKEN,
    }
    env.update(env_over)
    f = folder / iso.ENV_FILE
    f.write_text("".join(f"{k}={v}\n" for k, v in env.items() if v is not None))
    os.chmod(f, 0o600)
    return folder


def problems(folder, tmp_path, **kw):
    return iso.isolation_problems(folder, code_root=tmp_path / "code", environ=kw.pop("environ", {}), **kw)


def test_a_clean_folder_passes(tmp_path):
    assert problems(make_folder(tmp_path), tmp_path) == []


def test_a_folder_without_the_marker_is_refused(tmp_path):
    (tmp_path / "other").mkdir()
    assert "not a folder created by `setup`" in problems(tmp_path / "other", tmp_path)[0]


def test_a_loose_env_file_is_refused(tmp_path):
    folder = make_folder(tmp_path)
    os.chmod(folder / iso.ENV_FILE, 0o644)
    assert any("readable by others" in p for p in problems(folder, tmp_path))


@pytest.mark.parametrize("name", ["TELEGRAM_CHAT_ID", "PAYSTACK_SECRET_KEY", "OWNER_ALERT_CHAT_ID", "JWT_SECRET", "NOWPAYMENTS_API_KEY"])
def test_a_foreign_name_in_the_env_file_is_refused(tmp_path, name):
    folder = make_folder(tmp_path, **{name: "x"})
    assert any(name in p for p in problems(folder, tmp_path))


def test_a_database_url_that_is_not_this_folders_own_file_is_refused(tmp_path):
    folder = make_folder(tmp_path, DATABASE_URL="sqlite:////srv/live/mba_bot.db")
    assert any("DATABASE_URL" in p for p in problems(folder, tmp_path))


def test_a_lock_file_that_is_not_this_folders_own_is_refused(tmp_path):
    folder = make_folder(tmp_path, MBA_BOT_LOCK_FILE="/srv/live/mba_bot.lock")
    assert any("MBA_BOT_LOCK_FILE" in p for p in problems(folder, tmp_path))


def test_the_setting_values_are_pinned(tmp_path):
    for k, v in (("DEMO_RUNNER", "false"), ("EXCHANGE_TAKE_PROFIT", "maybe"), ("TAKE_PROFIT_MODE", "live"), ("TELEGRAM_BOT_TOKEN", "123:real")):
        d = tmp_path / k
        d.mkdir()
        folder = make_folder(d, **{k: v})
        assert any(k in p for p in problems(folder, d)), k


def test_a_database_without_the_scripts_version_number_is_refused(tmp_path):
    folder = make_folder(tmp_path)
    con = sqlite3.connect(folder / iso.DB_FILE)
    con.execute("create table customers (email text)")
    con.execute("insert into customers values ('someone@real.example')")
    con.commit()
    con.close()
    assert any("not this script's own" in p for p in problems(folder, tmp_path))


def _own_db(folder, *, customers=(iso.DEMO_EMAIL,), credentials=0, live_flag=False, accounts=1, target=iso.PLACEHOLDER_TARGET, with_target_column=True):
    con = sqlite3.connect(folder / iso.DB_FILE)
    con.execute("create table customers (email text)")
    con.execute("create table api_credentials (id integer)")
    con.execute("create table trading_accounts (live_trading_enabled_at text, bot_started_at text" + (", notification_target text)" if with_target_column else ")"))
    for c in customers:
        con.execute("insert into customers values (?)", (c,))
    for _ in range(credentials):
        con.execute("insert into api_credentials values (1)")
    for _ in range(accounts):
        if with_target_column:
            con.execute("insert into trading_accounts values (?, NULL, ?)", ("2026-01-01" if live_flag else None, target))
        else:
            con.execute("insert into trading_accounts values (?, NULL)", ("2026-01-01" if live_flag else None,))
    con.execute(f"PRAGMA user_version = {iso.USER_VERSION}")
    con.commit()
    con.close()


def test_the_scripts_own_database_passes(tmp_path):
    folder = make_folder(tmp_path)
    _own_db(folder)
    assert problems(folder, tmp_path) == []


@pytest.mark.parametrize(
    "kw, text",
    [({"customers": (iso.DEMO_EMAIL, "b@real.example")}, "customer other than"), ({"credentials": 1}, "live API credential"), ({"live_flag": True}, "live-enabled or bot-started"), ({"accounts": 2}, "more than one account")],
)
def test_a_database_that_looks_live_is_refused_even_with_the_scripts_version_number(tmp_path, kw, text):
    folder = make_folder(tmp_path)
    _own_db(folder, **kw)
    assert any(text in p for p in problems(folder, tmp_path))


def test_a_dotenv_file_above_the_code_is_refused(tmp_path):
    folder = make_folder(tmp_path)
    code = tmp_path / "code"
    (code / "src" / "mba_bot").mkdir(parents=True)
    (code / ".env").write_text("A=1\n")
    assert any(".env file exists above the code" in p for p in iso.isolation_problems(folder, code_root=code, environ={}))


def test_a_systemd_service_is_refused(tmp_path):
    assert any("systemd" in p for p in problems(make_folder(tmp_path), tmp_path, environ={"INVOCATION_ID": "abc"}))


def test_require_isolation_raises_with_the_reasons(tmp_path):
    with pytest.raises(iso.Refused) as e:
        iso.require_isolation(make_folder(tmp_path, JWT_SECRET="x"), code_root=tmp_path / "code", environ={})
    assert "JWT_SECRET" in str(e.value)


def test_the_app_environment_is_built_only_from_the_env_file():
    base = {"PATH": "/bin", "HOME": "/h", "DATABASE_URL": "sqlite:////srv/live.db", "ENCRYPTION_KEY": "LIVE", "TELEGRAM_BOT_TOKEN": "real", "PAYSTACK_SECRET_KEY": "p"}
    out = iso.clean_env({"DATABASE_URL": "sqlite:///own.db", "ENCRYPTION_KEY": "own"}, base)
    assert out["DATABASE_URL"] == "sqlite:///own.db" and out["ENCRYPTION_KEY"] == "own" and out["PATH"] == "/bin"
    assert "TELEGRAM_BOT_TOKEN" not in out and "PAYSTACK_SECRET_KEY" not in out and out["PYTHON_DOTENV_DISABLED"] == "1"


def test_the_meter_records_paths_never_query_strings_and_the_weight(tmp_path):
    t = {"now": 6000.0}
    m = iso.Meter(tmp_path / "m.jsonl", clock=lambda: t["now"])
    m.record("https://demo-fapi.binance.com/fapi/v1/openAlgoOrders?symbol=BNBUSDT&signature=SECRETSIG&timestamp=1", True, 120.0, {"X-MBX-USED-WEIGHT-1M": "7"})
    m.record("https://demo-fapi.binance.com/fapi/v3/positionRisk?signature=SECRETSIG", False, 300.0, {})
    t["now"] += 60
    m.record("https://demo-fapi.binance.com/fapi/v1/openAlgoOrders?x=1", True, 100.0, {"x-mbx-used-weight-1m": "9"})
    m.flush()
    text = (tmp_path / "m.jsonl").read_text()
    assert "SECRETSIG" not in text and "signature" not in text and "symbol=" not in text
    first, second = [json.loads(x) for x in text.splitlines()]
    assert first["requests"] == 2 and first["failed"] == 1 and first["max_used_weight_1m"] == 7 and first["by_path"]["/fapi/v1/openAlgoOrders"]["n"] == 1
    assert second["requests"] == 1 and second["max_used_weight_1m"] == 9


def test_the_meter_wraps_a_client_and_counts_without_changing_results(tmp_path):
    class C:
        last_response_headers = {"x-mbx-used-weight-1m": "3"}

        async def fetch(self, url, method="GET", headers=None, body=None):
            return {"ok": url}

    m = iso.Meter(tmp_path / "m.jsonl")
    c = m.wrap(C())
    assert asyncio.run(c.fetch("https://x.test/fapi/v1/a?sig=1")) == {"ok": "https://x.test/fapi/v1/a?sig=1"}
    assert m.rows == [("/fapi/v1/a", True, m.rows[0][2], 3, None)]


# --- the exchange-side commands, against the fake ----------------------------------------------------------------------------------------------------------------------------------------------------


def demo_settings(**kw):
    return make_settings(max_notional_multiplier=100.0, demo_runner=True, exchange_take_profit=True, take_profit_mode="off", **kw)


def demo_account(settings, *, live_credential=False, live_flag=False, target=iso.PLACEHOLDER_TARGET):
    account_id = new_account(settings, market_type="futures", notification_target=target)
    with session_scope() as s:
        a = s.get(TradingAccount, account_id)
        if not live_credential:
            for c in list(s.query(ApiCredential).filter_by(account_id=account_id)):
                s.delete(c)
        s.add(DemoCredential(account_id=account_id, encrypted_api_key=encrypt("k", key=settings.encryption_key), encrypted_api_secret=encrypt("s", key=settings.encryption_key)))
        a.demo_enabled_at = datetime.now(timezone.utc)
        a.live_trading_enabled_at = datetime.now(timezone.utc) if live_flag else None  # make_account enables live; an isolated demo account has neither flag
        a.bot_started_at = None
    return account_id


def run_force(client, settings, account_id, **kw):
    async def go():
        with session_scope(autoflush=False) as session:
            return await iso.force_entry(session, session.get(TradingAccount, account_id), client, settings, **kw)

    return asyncio.run(go())


def test_force_entry_goes_through_the_open_path_and_yields_a_stop_and_a_target(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    trade = run_force(client, settings, account_id, side="long", r_pct=0.5)
    assert trade is not None and trade.status == "open" and trade.is_demo is True
    orders = [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert sorted(bool(o.get("is_target")) for o in orders) == [False, True]
    (tgt,) = [o for o in orders if o.get("is_target")]
    assert tgt["close_position"] is True and tgt["reduce_only"] is False and tgt["trigger"] == pytest.approx(100.0 + (100.0 - 99.5))
    assert not client.violations


@pytest.mark.parametrize("what", ["live_credential", "live_flag"])
def test_force_entry_refuses_an_account_that_looks_live(db, monkeypatch, what):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings, **{what: True})
    with pytest.raises(iso.Refused, match="live"):
        run_force(client, settings, account_id)
    assert not [c for c in client.calls if c[0] == "create_order"]


def test_force_entry_refuses_when_the_setting_is_off_a_position_exists_or_orders_rest(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    import dataclasses

    with pytest.raises(iso.Refused, match="EXCHANGE_TAKE_PROFIT"):
        run_force(client, dataclasses.replace(settings, exchange_take_profit=False), account_id)
    asyncio.run(client.create_order("BTC/USDT:USDT", "market", "buy", 0.01, None, {"clientOrderId": "pre"}))
    with pytest.raises(iso.Refused, match="position"):
        run_force(client, settings, account_id)
    assert len([c for c in client.calls if c[0] == "create_order"]) == 1  # only the pre-existing one


def test_a_spot_account_is_refused(db, monkeypatch):
    settings = demo_settings()
    client = futures_client(price=100.0)
    account_id = new_account(settings, market_type="spot")
    with session_scope() as s:
        a = s.get(TradingAccount, account_id)
        for c in list(s.query(ApiCredential).filter_by(account_id=account_id)):
            s.delete(c)
        s.add(DemoCredential(account_id=account_id, encrypted_api_key="x", encrypted_api_secret="y"))
        a.demo_enabled_at = datetime.now(timezone.utc)
        a.live_trading_enabled_at = None
        a.bot_started_at = None
    with pytest.raises(iso.Refused, match="Futures"):
        run_force(client, settings, account_id)


def test_break_cancels_the_target_and_times_the_repair(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    run_force(client, settings, account_id, r_pct=0.5)
    t = {"n": 0}

    async def sleep(_):
        t["n"] += 1
        if t["n"] == 3:  # the "bot" puts a new target back on the third second
            await client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 100.5, "workingType": "CONTRACT_PRICE", "clientOrderId": "mbaREPAIRg2", "closePosition": True})

    clock = {"v": 0.0}

    def tick():
        clock["v"] += 1.0
        return clock["v"]

    res = asyncio.run(iso.break_order(client, client.symbol, "target", sleep=sleep, clock=tick))
    assert res["repaired"] is True and res["role"] == "target" and res["new_id_tail"] == "PAIRg2" and res["seconds"] >= 3.0


def test_break_refuses_when_there_is_not_exactly_one_order_of_that_role(db, monkeypatch):
    client = futures_client(price=100.0)
    with pytest.raises(iso.Refused, match="expected exactly one"):
        asyncio.run(iso.break_order(client, client.symbol, "stop"))


def test_cleanup_leaves_the_symbol_flat_with_no_bot_orders(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    run_force(client, settings, account_id, r_pct=0.5)
    assert client.position > 0
    res = asyncio.run(iso.cleanup_exchange(client, client.symbol))
    assert res == {"bot_orders_left": 0, "position_left": 0, "non_bot_orders_on_symbol": 0}
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_status_rows_use_r_multiples_and_no_balance(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    run_force(client, settings, account_id, r_pct=0.5)
    client.move_price(100.5)
    from mba_bot import scheduler

    asyncio.run(scheduler.recover_once(settings))
    with session_scope() as s:
        rows = iso.trade_rows(s)
    text = json.dumps(rows)
    assert "balance" not in text.lower()
    assert len(rows) == 1 and rows[0]["id"] and "r_multiple" in rows[0]


def test_the_script_has_no_key_argument_and_reads_no_environment_key():
    src = Path(iso.__file__).read_text()
    assert "--key" not in src and "--secret" not in src and "os.environ.get(\"DEMO_API" not in src
    assert "getpass.getpass" in src


def test_the_setting_may_be_false_for_the_switched_off_step(tmp_path):
    assert problems(make_folder(tmp_path, EXCHANGE_TAKE_PROFIT="false"), tmp_path) == []


def test_weigh_reports_the_weight_per_call_of_both_reads_from_the_header(db, monkeypatch):
    from helpers_live import install
    from mba_bot.venue import build_venue

    client = futures_client(price=100.0)
    install(monkeypatch, client)
    state = {"w": 10}
    orig_open, orig_pos = client.fetch_open_orders, client.fetch_positions

    async def open_orders(*a, **k):
        state["w"] += 1
        client.last_response_headers = {"x-mbx-used-weight-1m": str(state["w"])}
        return await orig_open(*a, **k)

    async def positions(*a, **k):
        state["w"] += 5
        client.last_response_headers = {"x-mbx-used-weight-1m": str(state["w"])}
        return await orig_pos(*a, **k)

    client.fetch_open_orders, client.fetch_positions = open_orders, positions
    venue = build_venue(client, market_type="futures", pair="BTC/USDT")

    async def go():
        await venue.prepare(managing=True)
        state["w"] = 10
        return await iso.weigh(client, venue, client.symbol, n=3, gap=0.0, sleep=lambda _: asyncio.sleep(0))

    res = asyncio.run(go())
    assert res["open_orders_call"]["weight_per_call_max"] == 1 and res["position_read"]["weight_per_call_max"] == 5
    assert res["check_every_15s"]["weight_per_minute_max"] == (1 + 5) * 4 and res["check_every_15s"]["requests_per_minute"] == 8


def test_fill_slots_stops_at_the_refusal_leaves_the_asked_number_free_and_the_bot_meets_the_limit(db, monkeypatch):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0, max_conditional_orders=5)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    res = asyncio.run(iso.fill_slots(client, client.symbol, 0.1, cap=20, leave=1))
    assert res["placed"] == 5 and "code=-4045" in res["refusal"] and res["freed"] == 1 and res["resting_fillers"] == 4
    trade = run_force(client, settings, account_id, r_pct=0.5)  # the bot's stop takes the one free slot; its target is refused
    assert trade is not None
    open_cond = [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert len([o for o in open_cond if o["client_id"].startswith("mba")]) == 1 and not [o for o in open_cond if o.get("is_target")]
    assert asyncio.run(iso.cancel_fillers(client, client.symbol)) == 4


def test_fill_slots_leaves_nothing_behind_when_no_refusal_comes(db, monkeypatch):
    client = futures_client(price=100.0)
    res = asyncio.run(iso.fill_slots(client, client.symbol, 0.1, cap=6, leave=1))
    assert res["refusal"] is None and res["placed"] == 6 and res["resting_fillers"] == 0
    assert not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_cleanup_also_removes_fillers(db, monkeypatch):
    client = futures_client(price=100.0, max_conditional_orders=5)
    asyncio.run(iso.fill_slots(client, client.symbol, 0.1, cap=20, leave=0))
    asyncio.run(iso.cleanup_exchange(client, client.symbol))
    assert not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_meter_summary_adds_up_the_minutes(tmp_path):
    t = {"now": 6000.0}
    m = iso.Meter(tmp_path / iso.METER_FILE, clock=lambda: t["now"])
    for _ in range(4):
        m.record("https://x/fapi/v1/openAlgoOrders?a=1", True, 100.0, {"x-mbx-used-weight-1m": "5"})
    t["now"] += 60
    for _ in range(4):
        m.record("https://x/fapi/v1/openAlgoOrders?a=1", True, 120.0, {"x-mbx-used-weight-1m": "8"})
    m.flush()
    s = iso.summarize_meter(tmp_path / iso.METER_FILE)
    assert s["minutes"] == 2 and s["requests"] == 8 and s["by_path"]["/fapi/v1/openAlgoOrders"]["per_minute"] == 4.0 and s["max_used_weight_1m"] == 8
    assert iso.summarize_meter(tmp_path / "none.jsonl") == {"minutes": 0}


# --- Card V part A: the account the main loop processes, and nothing that can send ----------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("target, text", [(None, "Delete the folder and run `setup` again"), ("123456789", "not the placeholder")])
def test_an_account_without_the_placeholder_target_is_refused(tmp_path, target, text):
    folder = make_folder(tmp_path)
    _own_db(folder, target=target)
    found = problems(folder, tmp_path)
    assert any(text in p for p in found)
    if target is None:
        assert any("older `setup`" in p and "main loop would skip it" in p for p in found)


def test_a_database_made_by_the_old_setup_without_the_column_is_refused_the_same_way(tmp_path):
    folder = make_folder(tmp_path)
    _own_db(folder, with_target_column=False)
    assert any("older `setup`" in p for p in problems(folder, tmp_path))


def test_an_account_with_the_placeholder_target_passes(tmp_path):
    folder = make_folder(tmp_path)
    _own_db(folder)
    assert problems(folder, tmp_path) == []


@pytest.mark.parametrize("token", ["123456:real-looking-token", None, ""])
def test_the_placeholder_telegram_token_is_required(tmp_path, token):
    folder = make_folder(tmp_path, TELEGRAM_BOT_TOKEN=token)
    assert any("TELEGRAM_BOT_TOKEN" in p for p in problems(folder, tmp_path))


def test_guard_prints_the_reason_for_an_old_folder(tmp_path, capsys):
    folder = make_folder(tmp_path)
    _own_db(folder, target=None)
    assert iso.cmd_guard(type("A", (), {"dir": str(folder)})()) == 1
    assert "NOT SAFE TO RUN" in capsys.readouterr().out


def test_setup_creates_the_account_with_the_placeholder_target_and_guard_then_passes(db, tmp_path, monkeypatch, capsys):
    """Drives cmd_setup itself with a fake keyboard and the fake exchange (the interactive prompt is the only part this cannot test)."""
    import getpass

    from mba_bot import exchange

    folder = tmp_path / "state"
    monkeypatch.setattr(os, "environ", {"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(tmp_path)})
    monkeypatch.setattr(iso, "dotenv_files_above", lambda code_root: [])
    answers = iter(["key-for-test", "secret-for-test"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))
    monkeypatch.setattr(exchange, "build_exchange_client", lambda **kw: futures_client(price=100.0))
    assert iso.cmd_setup(type("A", (), {"dir": str(folder), "pair": "BNB/USDT", "capital": 100.0, "poll_seconds": 30})()) == 0
    con = sqlite3.connect(folder / iso.DB_FILE)
    assert [r[0] for r in con.execute("select notification_target from trading_accounts")] == [iso.PLACEHOLDER_TARGET]
    con.close()
    assert iso.cmd_guard(type("A", (), {"dir": str(folder)})()) == 0
    out = capsys.readouterr().out
    assert "key-for-test" not in out and "secret-for-test" not in out


def block_network(monkeypatch):
    """Every way the process could reach a network (httpx, urllib, a raw socket) records the attempt, by host only, and fails."""
    import socket
    import urllib.request

    import httpx

    attempts: list[str] = []

    def refuse(kind, where):
        attempts.append(f"{kind} {where}")
        raise AssertionError(f"network attempt: {kind}")

    async def a_send(self, request, **kw):
        refuse("httpx", request.url.host)

    def s_send(self, request, **kw):
        refuse("httpx", request.url.host)

    monkeypatch.setattr(httpx.AsyncClient, "send", a_send)
    monkeypatch.setattr(httpx.Client, "send", s_send)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: refuse("urllib", "?"))
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: refuse("socket", str(addr[0]) if isinstance(addr, tuple) else "unix"))
    return attempts


def test_install_no_send_makes_every_notifier_a_log_line(monkeypatch, caplog):
    from mba_bot import scheduler
    from mba_bot.notifications import telegram, whatsapp

    attempts = block_network(monkeypatch)
    iso.install_no_send(monkeypatch.setattr)
    caplog.set_level("INFO", logger="isolated_demo")
    built = scheduler.build_notifier("telegram", telegram_bot_token=iso.FAKE_TELEGRAM_TOKEN, whatsapp_provider_token=None)
    asyncio.run(built.send(iso.PLACEHOLDER_TARGET, "hello"))
    asyncio.run(telegram.TelegramNotifier(iso.FAKE_TELEGRAM_TOKEN).send("1", "twelve chars"))  # a notifier built anywhere else
    asyncio.run(whatsapp.WhatsAppNotifier("tok").send("+100", "x"))
    assert attempts == []
    assert [r.getMessage() for r in caplog.records if r.name == "isolated_demo"] == ["demo notifier: would send 5 characters", "demo notifier: would send 12 characters", "demo notifier: would send 1 characters"]


def hand_closed_demo_trade(monkeypatch, *, install_guard: bool):
    """The demo account, one forced entry, then the position is closed by hand on the exchange. The next scheduler cycle books the close and notifies the account."""
    from helpers_live import install
    from mba_bot import scheduler
    from mba_bot.models import Trade

    settings = demo_settings(telegram_bot_token=iso.FAKE_TELEGRAM_TOKEN)
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    trade = run_force(client, settings, account_id, side="long", r_pct=0.5)
    assert trade is not None
    asyncio.run(client.create_order("BTC/USDT:USDT", "market", "sell", abs(client.position), None, {"reduceOnly": True, "clientOrderId": "hand-close"}))
    assert client.position == 0
    if install_guard:
        iso.install_no_send(monkeypatch.setattr)
    outcome = asyncio.run(scheduler._run_one_locked(account_id, settings))
    with session_scope() as s:
        status = s.query(Trade).one().status
    return outcome, status


def test_a_demo_cycle_makes_no_http_request_and_no_telegram_send(db, monkeypatch, caplog):
    attempts = block_network(monkeypatch)
    caplog.set_level("INFO", logger="isolated_demo")
    outcome, status = hand_closed_demo_trade(monkeypatch, install_guard=True)
    assert outcome == "ok" and status == "closed"  # the cycle ran to the end and booked the close, which notifies the account
    assert attempts == []
    assert [r.getMessage() for r in caplog.records if r.name == "isolated_demo" and "would send" in r.getMessage()]  # the notification WAS attempted, and only logged


def test_the_same_cycle_without_the_guard_does_reach_the_network_so_the_test_above_means_something(db, monkeypatch):
    attempts = block_network(monkeypatch)
    outcome, status = hand_closed_demo_trade(monkeypatch, install_guard=False)
    assert status == "closed"
    assert attempts and all(a.startswith("httpx api.telegram.org") for a in attempts)  # the real notifier tried to post to Telegram


def test_the_main_loop_processes_the_isolated_account_and_reaches_trade_management(db, monkeypatch):
    from helpers_live import FakeNotifier, install, run_cycle
    from mba_bot import trader

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    run_force(client, settings, account_id, side="long", r_pct=0.5)
    managed = []
    real = trader._manage_live_trade

    async def spy(session, account, c, trade, settings, notifier, **kw):
        managed.append(str(trade.id)[:8])
        return await real(session, account, c, trade, settings, notifier, **kw)

    monkeypatch.setattr(trader, "_manage_live_trade", spy)
    run_cycle(account_id, settings, FakeNotifier())
    assert len(managed) == 1
    with session_scope() as s:
        a = s.get(TradingAccount, account_id)
        assert a.last_scanned_at is not None and iso.scan_age_seconds(a) < 60
        assert iso.resolved_mode(a, settings) == "demo"


def test_an_account_with_no_target_is_skipped_by_the_main_loop_which_is_what_the_old_setup_did(db, monkeypatch, caplog):
    from helpers_live import FakeNotifier, install, run_cycle
    from mba_bot import trader

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings, target=None)
    run_force(client, settings, account_id, side="long", r_pct=0.5)
    managed = []
    real = trader._manage_live_trade

    async def spy(*a, **kw):
        managed.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(trader, "_manage_live_trade", spy)
    caplog.set_level("INFO")
    run_cycle(account_id, settings, FakeNotifier())
    assert managed == [] and "notification channel not linked yet, skipping until it is" in caplog.text
    with session_scope() as s:
        a = s.get(TradingAccount, account_id)
        assert a.last_scanned_at is None and iso.scan_age_seconds(a) is None


def test_the_mode_is_demo_for_the_isolated_account_and_paper_or_live_otherwise(db):
    settings = demo_settings()
    account_id = demo_account(settings)
    with session_scope() as s:
        a = s.get(TradingAccount, account_id)
        assert iso.resolved_mode(a, settings) == "demo"
        import dataclasses

        assert iso.resolved_mode(a, dataclasses.replace(settings, demo_runner=False)) == "paper"  # the switch is off in the env file
        a.live_trading_enabled_at = a.bot_started_at = datetime.now(timezone.utc)
        a.trial_ends_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        a.has_mainnet_credential  # property, read only
        assert iso.resolved_mode(a, settings) != "demo"


def test_the_status_banner_is_loud_for_paper_and_live_and_reports_the_scan_age():
    lines, is_demo = iso.status_banner("demo", 12.0, 30.0)
    assert is_demo and lines[0].startswith("MODE: DEMO") and "last scanned 12 s ago" in lines[1] and "processing this account" in lines[1]
    for mode in ("paper", "live"):
        lines, is_demo = iso.status_banner(mode, 5.0, 30.0)
        assert not is_demo and lines[0].startswith("!!! MODE: " + mode.upper()) and "NOT DEMO" in lines[0] and "DO NOT RUN force-entry" in lines[0]
    assert "never been processed by the main loop" in iso.status_banner("demo", None, 30.0)[0][1]
    assert "more than 3 poll intervals" in iso.status_banner("demo", 100.0, 30.0)[0][1]


def test_scan_age_treats_a_naive_database_time_as_utc():
    from types import SimpleNamespace

    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=timezone.utc)
    assert iso.scan_age_seconds(SimpleNamespace(last_scanned_at=datetime(2026, 1, 1, 12, 0, 0)), now) == 30.0
    assert iso.scan_age_seconds(SimpleNamespace(last_scanned_at=None), now) is None


def test_run_installs_the_no_send_guard_before_the_bot_starts(tmp_path, monkeypatch):
    """cmd_run is what the owner starts. When main.main() is reached, no notifier can send."""
    from mba_bot import exchange, main as bot_main, scheduler
    from mba_bot.notifications import telegram, whatsapp

    folder = make_folder(tmp_path)
    _own_db(folder)
    monkeypatch.setattr(os, "environ", {"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(tmp_path)})
    monkeypatch.setattr(iso, "dotenv_files_above", lambda code_root: [])
    for obj, name in ((exchange, "build_exchange_client"), (scheduler, "build_notifier"), (telegram.TelegramNotifier, "send"), (whatsapp.WhatsAppNotifier, "send")):
        monkeypatch.setattr(obj, name, getattr(obj, name))  # so the monkeypatch restores whatever cmd_run replaces
    seen = {}

    def fake_main():
        seen["notifier"] = scheduler.build_notifier("telegram", telegram_bot_token="t", whatsapp_provider_token=None)
        seen["telegram_send"] = telegram.TelegramNotifier.send.__name__
        seen["whatsapp_send"] = whatsapp.WhatsAppNotifier.send.__name__

    monkeypatch.setattr(bot_main, "main", fake_main)
    assert iso.cmd_run(type("A", (), {"dir": str(folder)})()) == 0
    assert type(seen["notifier"]).__name__ == "NoSendNotifier" and seen["telegram_send"] == "would_send" and seen["whatsapp_send"] == "would_send"


def test_status_exits_1_and_says_so_when_the_account_is_not_in_demo_mode(db, monkeypatch, capsys):
    """cmd_status through the real _with_account path, against the fake exchange: a paper-mode account makes it shout and exit 1."""
    from helpers_live import install

    import dataclasses
    from types import SimpleNamespace

    on = demo_settings()
    settings = dataclasses.replace(on, demo_runner=False)  # the switch is off: the account would be paper
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    demo_account(on)

    monkeypatch.setattr(iso, "require_isolation", lambda *a, **k: None)
    monkeypatch.setattr(iso, "_apply_clean_env", lambda folder: None)
    monkeypatch.setattr(iso, "_open_db", lambda: settings)
    monkeypatch.setattr(iso, "_demo_client", lambda account, s: client)
    rc = iso.cmd_status(SimpleNamespace(dir="/nowhere"))
    out = capsys.readouterr().out
    assert rc == 1 and "!!! MODE: PAPER, NOT DEMO" in out and '"mode": "paper"' in out
    monkeypatch.setattr(iso, "_open_db", lambda: on)
    assert iso.cmd_status(SimpleNamespace(dir="/nowhere")) == 0
    out = capsys.readouterr().out
    assert "MODE: DEMO" in out and '"mode": "demo"' in out and "never been processed" in out


def test_guard_prints_where_the_bot_is_imported_from_and_refuses_another_install(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    folder = make_folder(tmp_path)
    _own_db(folder)
    monkeypatch.setattr(iso, "dotenv_files_above", lambda code_root: [])
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # a CI machine can run under systemd; the guard's refusal for that is tested below
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    origin, own = iso.import_origin()
    assert own and Path(origin).resolve().is_relative_to((ROOT / "src").resolve())
    assert iso.cmd_guard(SimpleNamespace(dir=str(folder))) == 0
    assert f"mba_bot is imported from {origin}" in capsys.readouterr().out
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace(origin="/opt/mba-bot/src/mba_bot/__init__.py"))
    assert iso.cmd_guard(SimpleNamespace(dir=str(folder))) == 1
    assert "would be imported from /opt/mba-bot/src/mba_bot/__init__.py" in capsys.readouterr().out


def test_guard_refuses_when_the_environment_says_it_runs_under_systemd(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    folder = make_folder(tmp_path)
    _own_db(folder)
    monkeypatch.setattr(iso, "dotenv_files_above", lambda code_root: [])
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    monkeypatch.setenv("INVOCATION_ID", "abc")
    assert iso.cmd_guard(SimpleNamespace(dir=str(folder))) == 1
    assert "systemd" in capsys.readouterr().out


def test_a_folder_is_refused_when_only_journal_stream_is_set(tmp_path):
    folder = make_folder(tmp_path)
    assert problems(folder, tmp_path, environ={}) == []  # nothing else is wrong with this folder
    assert any("systemd" in p for p in problems(folder, tmp_path, environ={"JOURNAL_STREAM": "8:12345"}))


def test_a_folder_is_refused_when_only_invocation_id_is_set(tmp_path):
    folder = make_folder(tmp_path)
    assert problems(folder, tmp_path, environ={}) == []
    assert any("systemd" in p for p in problems(folder, tmp_path, environ={"INVOCATION_ID": "abc"}))


# --- B1: the meter records the class name and the Binance code of a failed request, nothing else -----------------------------------------------------------------------------------------------------


class _Boom(Exception):
    pass


def _failing_client(exc):
    class C:
        last_response_headers = {}

        async def fetch(self, url, method="GET", headers=None, body=None):
            raise exc

    return C()


def test_a_failed_request_is_recorded_with_its_class_name_and_binance_code_only(tmp_path):
    secret = "SUPERSECRETKEYVALUE0123456789"
    text = 'binanceusdm {"code":-2011,"msg":"Unknown order sent for ' + secret + '"} GET https://demo-fapi.binance.com/fapi/v1/algoOrder?symbol=BNBUSDT&signature=deadbeefdeadbeefdeadbeef&apiKey=' + secret
    m = iso.Meter(tmp_path / "m.jsonl", clock=lambda: 6000.0)
    c = m.wrap(_failing_client(_Boom(text)))
    with pytest.raises(_Boom):
        asyncio.run(c.fetch("https://demo-fapi.binance.com/fapi/v1/algoOrder?symbol=BNBUSDT&signature=deadbeef"))
    m.flush()
    raw = (tmp_path / "m.jsonl").read_text()
    for forbidden in (secret, "signature", "deadbeef", "symbol=", "apiKey", "Unknown order", "msg", "demo-fapi", "?"):
        assert forbidden not in raw
    (line,) = [json.loads(x) for x in raw.splitlines()]
    assert line["failed"] == 1 and line["by_path"]["/fapi/v1/algoOrder"]["errors"] == {"_Boom:-2011": 1}


def test_a_failure_without_a_code_keeps_only_the_class_name(tmp_path):
    m = iso.Meter(tmp_path / "m.jsonl", clock=lambda: 6000.0)
    c = m.wrap(_failing_client(_Boom("timed out talking to https://x.test/a?sig=SECRETSIG")))
    with pytest.raises(_Boom):
        asyncio.run(c.fetch("https://x.test/fapi/v1/a"))
    m.flush()
    raw = (tmp_path / "m.jsonl").read_text()
    assert "SECRETSIG" not in raw and "timed out" not in raw
    assert json.loads(raw)["by_path"]["/fapi/v1/a"]["errors"] == {"_Boom:none": 1}


def test_a_class_name_that_is_not_an_identifier_is_not_recorded_as_it_is(tmp_path):
    odd = type("not a plain name SECRETSIG", (Exception,), {})
    m = iso.Meter(tmp_path / "m.jsonl", clock=lambda: 6000.0)
    c = m.wrap(_failing_client(odd('{"code": -1021}')))
    with pytest.raises(Exception):
        asyncio.run(c.fetch("https://x.test/fapi/v1/a"))
    m.flush()
    raw = (tmp_path / "m.jsonl").read_text()
    assert "SECRETSIG" not in raw and json.loads(raw)["by_path"]["/fapi/v1/a"]["errors"] == {"Exception:-1021": 1}


def test_meter_summary_groups_failures_by_path_and_code(tmp_path, capsys):
    from types import SimpleNamespace

    t = {"now": 6000.0}
    m = iso.Meter(tmp_path / iso.METER_FILE, clock=lambda: t["now"])
    for code, n in ((-2011, 2), (-4130, 1)):
        for _ in range(n):
            m.record("https://x.test/fapi/v1/algoOrder?s=1", False, 10.0, {}, _Boom(f'{{"code":{code},"msg":"m"}}'))
    t["now"] += 60
    m.record("https://x.test/fapi/v1/algoOrder", False, 10.0, {}, _Boom('{"code":-2011,"msg":"m"}'))
    m.record("https://x.test/fapi/v3/positionRisk", True, 10.0, {})
    m.flush()
    s = iso.summarize_meter(tmp_path / iso.METER_FILE)
    assert s["failures_by_path_and_code"] == [
        {"path": "/fapi/v1/algoOrder", "error": "_Boom:-2011", "count": 3},
        {"path": "/fapi/v1/algoOrder", "error": "_Boom:-4130", "count": 1},
    ]
    assert "errors" not in s["by_path"]["/fapi/v3/positionRisk"]
    assert iso.cmd_meter_summary(SimpleNamespace(dir=str(tmp_path))) == 0
    assert "failures_by_path_and_code" in capsys.readouterr().out


# --- B2: watch ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def _watch_world(monkeypatch, *, open_trade: bool):
    from helpers_live import install

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    state = {"mark": 100.05}

    async def fetch_mark_price(symbol):
        return {"markPrice": state["mark"]}

    client.fetch_mark_price = fetch_mark_price
    account_id = demo_account(settings)
    if open_trade:
        trade = run_force(client, settings, account_id, side="long", r_pct=0.5)
        assert trade is not None
    return settings, client, account_id, state


def _watch(client, account_id, **kw):
    lines: list[str] = []

    async def go():
        with session_scope(autoflush=False) as session:
            return await iso.watch_loop(session, session.get(TradingAccount, account_id), client, out=lines.append, **kw)

    rc = asyncio.run(go())
    return rc, lines


def test_watch_ends_at_once_when_no_trade_is_open(db, monkeypatch):
    _, client, account_id, _ = _watch_world(monkeypatch, open_trade=False)
    slept = []

    async def sleep(s):
        slept.append(s)

    rc, lines = _watch(client, account_id, max_minutes=30, interval=30, sleep=sleep)
    assert rc == 0 and slept == [] and len(lines) == 1 and "no trade is open" in lines[0] and "last 100" in lines[0] and "mark 100.05" in lines[0]


def test_watch_prints_price_mark_gap_and_the_distance_to_stop_and_target_in_r(db, monkeypatch):
    _, client, account_id, _ = _watch_world(monkeypatch, open_trade=True)
    client.price = 100.1
    ticks = {"n": 0}

    async def sleep(s):
        ticks["n"] += 1

    t = {"now": 0.0}

    def clock():
        t["now"] += 31.0
        return t["now"]

    rc, lines = _watch(client, account_id, max_minutes=0.4, interval=30, sleep=sleep, clock=clock)
    first = lines[0]
    assert "last 100.1" in first and "mark 100.05" in first and "mark-last -0.05" in first and "%)" in first
    assert " long stop +1.20R away target +0.80R away" in first and "| trade " in first


def test_watch_ends_at_max_minutes_with_the_trade_still_open(db, monkeypatch):
    _, client, account_id, _ = _watch_world(monkeypatch, open_trade=True)
    t = {"now": 0.0}

    async def sleep(s):
        t["now"] += s

    rc, lines = _watch(client, account_id, max_minutes=2, interval=30, sleep=sleep, clock=lambda: t["now"])
    assert rc == 0 and len(lines) == 6  # five price lines, then the stop line
    assert "stopped after 2 minute(s)" in lines[-1] and "still open" in lines[-1]
    assert t["now"] == 120.0  # four sleeps of 30 s, then the limit


def test_watch_prints_a_final_close_line_with_reason_exit_and_r(db, monkeypatch):
    from mba_bot.models import Trade

    _, client, account_id, _ = _watch_world(monkeypatch, open_trade=True)
    calls = {"n": 0}

    async def sleep(s):
        calls["n"] += 1
        with session_scope() as s2:
            tr = s2.query(Trade).filter(Trade.account_id == account_id).one()
            tr.status, tr.close_reason, tr.exit_price = "closed", "exchange_take_profit", tr.target_price

    rc, lines = _watch(client, account_id, max_minutes=30, interval=30, sleep=sleep)
    assert rc == 0 and calls["n"] == 1
    assert "no trade is open" in lines[-2]
    assert "closed: close_reason exchange_take_profit exit 100.5 r_multiple 1.0" in lines[-1]


def test_watch_places_no_order_and_refuses_a_folder_that_is_not_isolated(db, monkeypatch, tmp_path):
    from types import SimpleNamespace

    _, client, account_id, _ = _watch_world(monkeypatch, open_trade=True)
    before = [c for c in client.calls if c[0] in ("create_order", "cancel_order")]

    async def sleep(s):
        return None

    ticks = iter(range(0, 1000, 5))
    _watch(client, account_id, max_minutes=0.01, interval=1, sleep=sleep, clock=lambda: next(ticks))
    assert [c for c in client.calls if c[0] in ("create_order", "cancel_order")] == before
    bare = tmp_path / "not-isolated"
    bare.mkdir()
    with pytest.raises(iso.Refused):
        iso.cmd_watch(SimpleNamespace(dir=str(bare), max_minutes=1, interval=1))


# --- B3: force-entry writes the bot's own log lines to demo.log for the length of the call ---------------------------------------------------------------------------------------------------------


def test_force_entry_attaches_a_demo_log_handler_for_the_call_and_removes_it_after(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace

    from mba_bot import log_safety

    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(iso, "require_isolation", lambda *a, **k: None)
    log = logging.getLogger("mba_bot")
    level_before, handlers_before = log.level, list(log.handlers)
    seen = {}

    def fake_with_account(args, fn):
        files = [h for h in log.handlers if isinstance(h, logging.FileHandler)]
        seen["attached"] = [h.baseFilename for h in files]
        logging.getLogger("mba_bot.lifecycle").info("trade 12345678: protective stop placed at 99.5 (client id ...abcdef12)")
        return 0

    monkeypatch.setattr(iso, "_with_account", fake_with_account)
    try:
        rc = iso.cmd_force_entry(SimpleNamespace(dir=str(folder), side="long", r_pct=0.2))
    finally:
        log_safety.uninstall_log_safety()
    assert rc == 0
    assert seen["attached"] == [str((folder / iso.LOG_FILE).resolve())]  # attached DURING the call, to demo.log of the state folder
    assert list(log.handlers) == handlers_before and log.level == level_before  # removed (and the level restored) AFTER
    text = (folder / iso.LOG_FILE).read_text()
    assert " INFO mba_bot.lifecycle: trade 12345678: protective stop placed at 99.5" in text  # run's line format


# --- X2: watch output is flushed line by line ------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_the_default_watch_output_flushes_every_line(monkeypatch):
    flushes = []

    class Rec:
        def __init__(self):
            self.text = ""

        def write(self, s):
            self.text += s

        def flush(self):
            flushes.append(self.text)

    monkeypatch.setattr(sys, "stdout", Rec())
    iso._emit("first line")
    assert flushes and flushes[-1].startswith("first line")
    import inspect

    assert inspect.signature(iso.watch_loop).parameters["out"].default is iso._emit  # cmd_watch passes no `out`: this is what it uses


def test_a_watch_line_is_readable_through_a_real_pipe_before_the_process_ends():
    import select
    import subprocess

    code = "import sys, time; sys.path.insert(0, %r); import isolated_demo as iso; iso._emit('watch line'); time.sleep(8)" % str(ROOT / "ops" / "testnet")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONUNBUFFERED": ""})
    try:
        ready, _, _ = select.select([proc.stdout], [], [], 5.0)
        assert ready, "no line was readable while the process was still running (output stuck in the block buffer)"
        assert proc.stdout.readline().strip() == "watch line" and proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


# --- X3: force-entry refuses a folder that is not isolated before it writes anything -----------------------------------------------------------------------------------------------------------------


def test_force_entry_refuses_a_non_isolated_folder_and_creates_no_demo_log(tmp_path):
    from types import SimpleNamespace

    bare = tmp_path / "not-isolated"
    bare.mkdir()
    with pytest.raises(iso.Refused):
        iso.cmd_force_entry(SimpleNamespace(dir=str(bare), side="long", r_pct=0.2))
    assert not (bare / iso.LOG_FILE).exists() and list(bare.iterdir()) == []


# --- X4: the status output rounds exit and r_multiple for display only ------------------------------------------------------------------------------------------------------------------------------


def test_trade_rows_rounds_exit_and_r_for_display_without_changing_the_database(db, monkeypatch):
    from helpers_live import install
    from mba_bot.models import Trade

    settings = demo_settings()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = demo_account(settings)
    trade = run_force(client, settings, account_id, side="long", r_pct=0.5)
    noisy = 99.99999999999999
    with session_scope() as s:
        t = s.query(Trade).filter(Trade.account_id == account_id).one()
        t.status, t.close_reason, t.exit_price, t.entry_price, t.initial_stop_price = "closed", "externally_closed", noisy, 100.0, 99.5
    with session_scope() as s:
        (row,) = iso.trade_rows(s)
        assert row["exit"] == 100.0 and row["r_multiple"] == 0.0 and str(row["r_multiple"]) == "0.0"  # negative zero shown as 0.0
        assert s.query(Trade).filter(Trade.account_id == account_id).one().exit_price == noisy  # the stored value is untouched
    assert iso._display_number(None) is None and iso._display_number(-0.0) == 0.0 and str(iso._display_number(-1e-12)) == "0.0"
    assert iso._display_number(7.999999999999999) == 8.0 and iso._display_number(1.23456789012) == 1.23456789
