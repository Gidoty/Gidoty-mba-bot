"""One bot, one set of features (docs/safety/bot_wide_features.md): the strategy set is a bot-level setting, the same for every account, and nothing reads an account id, name or the retired per-account column.

PROVES: two accounts with different histories and different values in the retired column get identical strategy access under the same bot setting; changing the setting changes both; the default is EMA only;
the retired column, the admin override and the customer choice grant nothing; no source file decides a feature from an account id, e-mail or bot code; the owner's data step reports first, changes nothing by
default, backs up before it clears and leaves behaviour untouched. DOES NOT PROVE anything about the live exchange."""
from __future__ import annotations

import csv
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers_live import make_settings, new_account
from test_live_donchian import db  # noqa: F401  (db is the fixture)

from mba_bot import multi_trade, setup_advice as sa, strategy_availability, trader
from mba_bot.config import load_settings, parse_enabled_strategies
from mba_bot.db import session_scope
from mba_bot.models import Trade, TradingAccount

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "mba_bot"
DON, RSI = "donchian_breakout_v1", "rsi_mr_v1"


def two_different_accounts(st):
    """A: the old grant in the retired column, a history of closed trades. B: nothing in the column, no history."""
    a = new_account(st, market_type="futures", email="hist-a@example.com")
    b = new_account(st, market_type="futures", email="hist-b@example.com")
    with session_scope() as s:
        acc_a, acc_b = s.get(TradingAccount, a), s.get(TradingAccount, b)
        acc_a.extra_strategies, acc_b.extra_strategies = "donchian_breakout_v1,rsi_mr_v1", None
        acc_a.pair_selection_mode = acc_b.pair_selection_mode = "auto"
        for i in range(3):
            s.add(Trade(account_id=a, side="long", is_paper=False, entry_price=100.0, quantity=1.0, stop_loss_price=90.0, status="closed", pair="BTC/USDT",
                        exit_price=95.0, pnl=-5.0, closed_at=datetime.now(timezone.utc) - timedelta(days=i + 1), close_reason="stop_loss", live_slot=None))
    return a, b


def access(st, aid):
    with session_scope() as s:
        acct = s.get(TradingAccount, aid)
        facts = sa.Facts(switch_multi=False, risk_pct_max=2.0, max_notional_multiplier=3.0, futures_max_leverage=None, live_total_risk_cap_pct=3.0, donchian_risk_pct=0.5, rsi_risk_pct=0.5,
                         rsi_live=True, donchian_live=True, daily_limit_now=None, reference_value=None, strategies_enabled=multi_trade.bot_strategies(st))
        notes = sorted(n["id"] for n in sa.advise(acct, facts))
        return (sorted(multi_trade.bot_strategies(st)), trader._auto_new_strategies(st, acct, False), notes)


def test_two_accounts_with_different_histories_get_identical_access_and_the_setting_changes_both(db):
    for setting in ("ema", "ema,donchian", "ema,rsi", "ema,donchian,rsi"):
        st = make_settings(enabled_strategies=setting, live_donchian=True, live_rsi_mr=True, donchian_enabled=True, rsi_mr_enabled=True)
        a, b = two_different_accounts(st) if setting == "ema" else (a, b)
        assert access(st, a) == access(st, b), setting
    st_ema = make_settings(enabled_strategies="ema", live_donchian=True, live_rsi_mr=True, donchian_enabled=True, rsi_mr_enabled=True)
    st_all = make_settings(enabled_strategies="ema,donchian,rsi", live_donchian=True, live_rsi_mr=True, donchian_enabled=True, rsi_mr_enabled=True)
    assert access(st_ema, a)[1] == access(st_ema, b)[1] == []                       # the account that held the old grant gets nothing the other does not
    assert access(st_all, a)[1] == access(st_all, b)[1] == [DON, RSI]               # and both gain the same when the bot enables them
    assert access(st_all, a) != access(st_ema, a) and access(st_all, b) != access(st_ema, b)


def test_the_default_is_ema_only_and_a_typo_never_enables_anything(monkeypatch):
    monkeypatch.delenv("ENABLED_STRATEGIES", raising=False)
    st = load_settings()
    assert st.enabled_strategies == "ema" and multi_trade.bot_strategies(st) == frozenset() and strategy_availability.enabled(st) == ("ema_cross_atr_v1",)
    from mba_bot.config import Settings

    assert Settings.__dataclass_fields__["enabled_strategies"].default == "ema"  # the dataclass default too, not only the environment default
    for raw in ("on", "true", "1", "all", "donchian rsi", "ema;rsi", "dochian", "RSI_MR"):
        assert parse_enabled_strategies(raw) == "ema", raw
    assert parse_enabled_strategies("rsi, donchian") == "ema,donchian,rsi"


def test_the_retired_column_grants_nothing(db):
    st = make_settings(enabled_strategies="ema", live_donchian=True, live_rsi_mr=True)
    a, b = two_different_accounts(st)
    assert not hasattr(multi_trade, "account_strategies")
    with session_scope() as s:
        for aid in (a, b):
            assert trader._auto_new_strategies(st, s.get(TradingAccount, aid), False) == []


def test_there_is_no_admin_override_and_no_customer_choice_route(db):
    from mba_bot.api.app import app

    paths = app.openapi()["paths"]
    writers = [(p, m) for p, ops in paths.items() if p.endswith("/strategies") for m in ops if m in ("post", "put", "patch", "delete")]
    assert writers == []
    assert "get" in paths["/api/account/strategies"]       # the read stays, and shows the bot's set
    assert not hasattr(__import__("mba_bot.admin_actions", fromlist=["x"]), "set_strategies")


def test_no_source_file_decides_a_feature_from_an_account_id_name_or_the_retired_column():
    allowed_email = {"auth.py", "admin_enroll.py", "admin_auth.py", "admin_service.py", "admin.py", "billing"}
    pat_identity = re.compile(r"(account|acct|a)\.(id|bot_code|name)\s*(==|!=|in\b)|\.email\s*(==|!=)|bot_code\s*(==|!=)|OWNER_ACCOUNT|owner_account")
    pat_column = re.compile(r"extra_strategies")
    bad_identity, bad_column = [], []
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        if any(part in allowed_email for part in path.parts) or path.name in allowed_email:
            pass
        else:
            for n, line in enumerate(text.splitlines(), 1):
                if pat_identity.search(line) and "Trade." not in line and "select" not in line and ".where" not in line and "filter" not in line and "TradingAccount" not in line and "Customer" not in line and "ids[" not in line and "decision" not in line.lower():
                    bad_identity.append(f"{path.name}:{n}: {line.strip()[:100]}")
        if path.name != "models.py" and pat_column.search(text):
            code = [l for l in text.splitlines() if pat_column.search(l) and not l.lstrip().startswith("#") and '"""' not in l]
            bad_column += [f"{path.name}: {l.strip()[:100]}" for l in code]
    assert bad_identity == [], bad_identity
    assert bad_column == [], bad_column


def test_the_column_is_read_nowhere_but_its_definition():
    hits = [p.name for p in SRC.rglob("*.py") if p.name != "models.py" and re.search(r"\.extra_strategies|getattr\([^)]*extra_strategies", p.read_text())]
    assert hits == []


# ------------------------------------------------------------------------------------------------ the owner's data step
def test_the_data_step_reports_first_changes_nothing_by_default_and_backs_up_before_clearing(tmp_path, capsys):
    sys.path.insert(0, str(ROOT / "ops" / "db"))
    import retire_extra_strategies as step

    path = tmp_path / "x.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trading_accounts (id text, extra_strategies text)")
    con.executemany("INSERT INTO trading_accounts VALUES (?, ?)", [("a1", "donchian_breakout_v1,rsi_mr_v1"), ("a2", "none"), ("a3", None), ("a4", "")])
    con.commit()
    con.close()
    assert step.main(["--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "with a non-empty extra_strategies value: 2" in out and "a1" not in out and "clearing it changes no behaviour" in out
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM trading_accounts WHERE extra_strategies IS NOT NULL").fetchone()[0] == 3  # untouched
    assert step.main(["--db", str(path), "--apply"]) == 2                       # needs the backup file
    backup = tmp_path / "old.csv"
    assert step.main(["--db", str(path), "--apply", "--backup", str(backup)]) == 0
    rows = list(csv.reader(open(backup)))
    assert rows[0] == ["account_id", "extra_strategies"] and sorted(r[0] for r in rows[1:]) == ["a1", "a2"] and ["a1", "donchian_breakout_v1,rsi_mr_v1"] in rows
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM trading_accounts WHERE extra_strategies IS NOT NULL").fetchone()[0] == 0
    ro = step.main(["--db", str(path)])  # report mode on the cleared database
    assert ro == 0 and "non-empty extra_strategies value: 0" in capsys.readouterr().out
