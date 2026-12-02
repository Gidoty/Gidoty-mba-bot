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


def _own_db(folder, *, customers=(iso.DEMO_EMAIL,), credentials=0, live_flag=False, accounts=1):
    con = sqlite3.connect(folder / iso.DB_FILE)
    con.execute("create table customers (email text)")
    con.execute("create table api_credentials (id integer)")
    con.execute("create table trading_accounts (live_trading_enabled_at text, bot_started_at text)")
    for c in customers:
        con.execute("insert into customers values (?)", (c,))
    for _ in range(credentials):
        con.execute("insert into api_credentials values (1)")
    for _ in range(accounts):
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
    assert m.rows == [("/fapi/v1/a", True, m.rows[0][2], 3)]


# --- the exchange-side commands, against the fake ----------------------------------------------------------------------------------------------------------------------------------------------------


def demo_settings(**kw):
    return make_settings(max_notional_multiplier=100.0, demo_runner=True, exchange_take_profit=True, take_profit_mode="off", **kw)


def demo_account(settings, *, live_credential=False, live_flag=False):
    account_id = new_account(settings, market_type="futures")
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
