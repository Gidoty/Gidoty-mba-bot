"""A healthy recovery check costs two exchange requests (open conditional orders, position read) once the market data and leverage brackets are carried between passes (recovery_cache.py).

PROVES, with the REAL ccxt binanceusdm client (version in the environment) whose lowest-level `fetch` is replaced by a stub that returns canned Binance-shaped answers per URL path and records every path:
pass 1 includes the market read and the bracket read; pass 2 on the same trade inside the account-mode window makes exactly two requests; a TTL expiry re-reads both; demo and live entries are separate; account B never
uses account A's brackets; a mismatch sends the pass to reconcile_trade after a fresh market read; an exception drops the entry.
DOES NOT PROVE: anything about Binance's real answers (the canned answers are written from the documented field names), the request counts of a ccxt version other than the installed one."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_recovery_environment import (  # noqa: E402,F401
    DEMO_KEY,
    LIVE_PAIR,
    World,
    _clean,
    add_demo_credential,
    delete_resting,
    mixed_account,
    on,
    open_trade,
    recover,
    trades_of,
)
from test_live_donchian import db  # noqa: E402,F401

from helpers_live import new_account  # noqa: E402

from mba_bot import exchange, exchange_target, lifecycle, recovery_cache, venue  # noqa: E402
from mba_bot.crypto_utils import encrypt  # noqa: E402
from mba_bot.db import session_scope  # noqa: E402
from mba_bot.models import DemoCredential  # noqa: E402

DEMO_PAIR = "ETH/USDT"
_REAL_BUILD = exchange.build_exchange_client  # the real builder, captured before any fixture replaces it with a fake


def _symbol(name, base):
    return {
        "symbol": name, "pair": name, "contractType": "PERPETUAL", "deliveryDate": 4133404800000, "onboardDate": 1569398400000, "status": "TRADING",
        "maintMarginPercent": "2.5000", "requiredMarginPercent": "5.0000", "baseAsset": base, "quoteAsset": "USDT", "marginAsset": "USDT",
        "pricePrecision": 2, "quantityPrecision": 3, "baseAssetPrecision": 8, "quotePrecision": 8, "underlyingType": "COIN", "underlyingSubType": [],
        "triggerProtect": "0.0500", "liquidationFee": "0.012500", "marketTakeBound": "0.05",
        "filters": [
            {"filterType": "PRICE_FILTER", "minPrice": "0.10", "maxPrice": "1000000", "tickSize": "0.10"},
            {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "120", "stepSize": "0.001"},
            {"filterType": "MAX_NUM_ORDERS", "limit": 200}, {"filterType": "MAX_NUM_ALGO_ORDERS", "limit": 10},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
            {"filterType": "PERCENT_PRICE", "multiplierUp": "1.0500", "multiplierDown": "0.9500", "multiplierDecimal": "4"},
        ],
        "orderTypes": ["LIMIT", "MARKET", "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET"],
        "timeInForce": ["GTC", "IOC", "FOK", "GTX"],
    }


EXCHANGE_INFO = {"timezone": "UTC", "serverTime": 1700000000000, "rateLimits": [], "exchangeFilters": [], "assets": [], "symbols": [_symbol("BTCUSDT", "BTC"), _symbol("ETHUSDT", "ETH")]}


class Wire:
    """Real ccxt clients with a stubbed `fetch`: one canned answer per URL path, and a list of every path requested (per environment). The canned open orders and positions follow the DB trades given to `follow`."""

    def __init__(self, monkeypatch):
        self.requests: list[tuple[bool, str]] = []  # (sandbox, path)
        self.trades: list = []  # (is_demo, trade-as-dict)
        self.position = 0.5
        self.fail_paths: set[str] = set()
        self.keys: dict[str, str] = {}  # account id -> the api key its client must carry (an exchange account only shows its own orders)
        self.key_of_client: dict[bool, str] = {}
        self.drop_target = False
        self._orig = _REAL_BUILD
        monkeypatch.setattr(exchange, "build_exchange_client", self._build)

    def follow(self, account_id, key=None):
        self.trades = [x for x in self.trades if x[1].get("owner") != account_id]
        self.trades += [(bool(t.is_demo), dict(owner=account_id, key=key, id=t.id, pair=t.pair, stop=t.stop_loss_price, target=t.target_price, attempt=t.protection_attempt or 0, seq=t.target_seq or 1, side=t.side)) for t in trades_of(account_id)]

    def paths(self, sandbox=None, since=0):
        return [p for sb, p in self.requests[since:] if sandbox is None or sb == sandbox]

    def _build(self, **kw):
        client = self._orig(**kw)
        client.enableRateLimit = False
        sandbox = bool(kw.get("sandbox"))
        api_key = kw.get("api_key")

        async def fetch(url, method="GET", headers=None, body=None):
            path = "/" + url.split("?")[0].split("/", 3)[3]
            self.requests.append((sandbox, path))
            return self._answer(sandbox, path, api_key)

        client.fetch = fetch
        return client

    def _answer(self, sandbox, path, api_key=None):
        if any(f in path for f in self.fail_paths):
            raise RuntimeError("canned failure")
        if "exchangeInfo" in path:
            return EXCHANGE_INFO
        if "positionSide/dual" in path:
            return {"dualSidePosition": False}
        if "multiAssetsMargin" in path:
            return {"multiAssetsMargin": False}
        if "leverageBracket" in path:
            return [{"symbol": s, "brackets": [{"bracket": 1, "initialLeverage": 125, "notionalCap": 50000, "notionalFloor": 0, "maintMarginRatio": 0.004, "cum": 0.0}]} for s in ("BTCUSDT", "ETHUSDT")]
        if "positionRisk" in path:
            return [self._position(p, api_key) for p in ("BTCUSDT", "ETHUSDT")]
        if "openAlgoOrders" in path:
            return self._algo_orders(sandbox, api_key)
        if "capital/config" in path or "allPairs" in path:
            return []
        if "portfolio/account" in path or "papi" in path:
            raise RuntimeError("no portfolio margin")
        return {}

    def _own(self, t, api_key):
        return t.get("key") is None or t["key"] == api_key

    def _position(self, symbol, api_key=None):
        mine = [t for sb, t in self.trades if t["pair"].replace("/", "") == symbol and self._own(t, api_key)]
        amount = self.position if mine else 0.0
        return {"symbol": symbol, "positionAmt": f"{amount:.3f}", "entryPrice": "100", "markPrice": "100", "unRealizedProfit": "0", "liquidationPrice": "0", "leverage": "5", "maxNotionalValue": "1000000",
                "marginType": "cross", "isolatedMargin": "0", "isAutoAddMargin": "false", "positionSide": "BOTH", "notional": "0", "isolatedWallet": "0", "updateTime": 1700000000000}

    def _algo_orders(self, sandbox, api_key=None):
        out = []
        for demo, t in self.trades:
            if demo != sandbox or not self._own(t, api_key):
                continue
            base = lifecycle.CLIENT_ID_PREFIX + t["id"].replace("-", "")[:24]
            close_side = "SELL" if t["side"] == "long" else "BUY"
            sym = t["pair"].replace("/", "")
            out.append({"algoId": 1, "clientAlgoId": f"{base}s{t['attempt']}", "algoType": "CONDITIONAL", "orderType": "STOP_MARKET", "symbol": sym, "side": close_side, "positionSide": "BOTH",
                        "triggerPrice": f"{t['stop']:.2f}", "workingType": "MARK_PRICE", "closePosition": True, "algoStatus": "NEW", "quantity": "0.000", "reduceOnly": False, "createTime": 1700000000000, "updateTime": 1700000000000})
            if t["target"] is not None and not self.drop_target:
                out.append({"algoId": 2, "clientAlgoId": exchange_target.target_cid(_Fake(t)), "algoType": "CONDITIONAL", "orderType": "TAKE_PROFIT_MARKET", "symbol": sym, "side": close_side, "positionSide": "BOTH",
                            "triggerPrice": f"{t['target']:.2f}", "workingType": "CONTRACT_PRICE", "closePosition": True, "algoStatus": "NEW", "quantity": "0.000", "reduceOnly": False, "createTime": 1700000000000, "updateTime": 1700000000000})
        return out


class _Fake:
    def __init__(self, t):
        self.id, self.target_seq = t["id"], t["seq"]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _cache_reset(monkeypatch):
    recovery_cache.clear()
    exchange._MODE_VERIFIED_AT.clear()
    clock = Clock()
    monkeypatch.setattr(recovery_cache, "_now", clock)
    yield clock
    recovery_cache.clear()
    exchange._MODE_VERIFIED_AT.clear()


def rig(monkeypatch, *, live_trade=False, demo_trade=True):
    """DB trades are opened through the fake exchange (test_recovery_environment.World); the recovery pass then runs on REAL ccxt clients."""
    world, settings, account_id = mixed_account(monkeypatch, live_trade=live_trade, demo_trade=demo_trade, demo_pair=DEMO_PAIR)
    wire = Wire(monkeypatch)
    wire.follow(account_id)
    return wire, settings, account_id


def one_pass(wire, settings):
    n = len(wire.requests)
    recover(settings)
    return wire.requests[n:]


def names(reqs):
    return sorted(p.rsplit("/", 1)[-1] for _, p in reqs)


HEALTHY = sorted(["openAlgoOrders", "positionRisk"])


def test_pass_one_reads_the_markets_and_the_brackets(monkeypatch):
    wire, settings, _ = rig(monkeypatch)
    first = names(one_pass(wire, settings))
    assert "exchangeInfo" in first and "leverageBracket" in first
    assert "openAlgoOrders" in first and "positionRisk" in first


def test_second_pass_inside_the_mode_window_makes_exactly_two_requests(monkeypatch):
    wire, settings, _ = rig(monkeypatch)
    one_pass(wire, settings)
    assert names(one_pass(wire, settings)) == HEALTHY
    assert names(one_pass(wire, settings)) == HEALTHY


def test_a_ttl_expiry_reads_markets_and_brackets_again(monkeypatch, _cache_reset):
    wire, settings, _ = rig(monkeypatch)
    one_pass(wire, settings)
    assert names(one_pass(wire, settings)) == HEALTHY
    _cache_reset.t += recovery_cache.CACHE_TTL_SECONDS + 1
    third = names(one_pass(wire, settings))
    assert "exchangeInfo" in third and "leverageBracket" in third
    assert names(one_pass(wire, settings)) == HEALTHY  # and the entries are renewed


def test_demo_and_live_entries_are_separate(monkeypatch):
    wire, settings, account_id = rig(monkeypatch, live_trade=True, demo_trade=False)
    one_pass(wire, settings)  # live entry exists now
    # a demo trade on the same account: its first pass must still read the demo markets and brackets itself
    world = World(monkeypatch, demo_pair=DEMO_PAIR)
    open_trade(world, account_id, settings, demo=True, pair=DEMO_PAIR)
    wire2 = Wire(monkeypatch)
    wire2.follow(account_id)
    reqs = one_pass(wire2, settings)
    demo_names = names([r for r in reqs if r[0]])
    live_names = names([r for r in reqs if not r[0]])
    assert "exchangeInfo" in demo_names and "leverageBracket" in demo_names
    assert live_names == HEALTHY
    again = one_pass(wire2, settings)
    assert names([r for r in again if r[0]]) == HEALTHY and names([r for r in again if not r[0]]) == HEALTHY


def test_account_b_does_not_use_account_a_brackets(monkeypatch):
    wire, settings, a_id = rig(monkeypatch)
    wire.follow(a_id, key=DEMO_KEY)
    one_pass(wire, settings)
    assert names(one_pass(wire, settings)) == HEALTHY
    # a second account with its own demo credential and its own demo trade on the same symbol
    world = World(monkeypatch, demo_pair=DEMO_PAIR)
    b_id = new_account(settings, market_type="futures", pair=LIVE_PAIR, email="second@example.com")
    key_b = "synthetic-demo-key-0002"
    with session_scope() as s:
        s.add(DemoCredential(account_id=b_id, encrypted_api_key=encrypt(key_b, key=settings.encryption_key), encrypted_api_secret=encrypt("synthetic-demo-secret-0002", key=settings.encryption_key)))
    open_trade(world, b_id, settings, demo=True, pair=DEMO_PAIR)
    wire2 = Wire(monkeypatch)
    wire2.follow(a_id, key=DEMO_KEY)
    wire2.follow(b_id, key=key_b)
    reqs = one_pass(wire2, settings)
    # account A is cached and costs no bracket read; account B has no entry of its own and must read the brackets itself
    assert [n for n in names(reqs) if n == "leverageBracket"] == ["leverageBracket"]
    assert recovery_cache.get_brackets(b_id, True, "ETH/USDT:USDT") is not None
    assert recovery_cache.get_brackets(a_id, True, "ETH/USDT:USDT") is not None
    assert names(one_pass(wire2, settings)) == sorted(HEALTHY * 2)


def test_a_mismatch_reads_the_markets_again_before_the_repair_path(monkeypatch):
    wire, settings, account_id = rig(monkeypatch)
    one_pass(wire, settings)
    assert names(one_pass(wire, settings)) == HEALTHY
    wire.drop_target = True  # the exchange no longer shows the target: not healthy
    seen = {}
    real = lifecycle.reconcile_trade

    async def spy(ctx, trade):
        seen["requests"] = list(wire.requests)
        return await real(ctx, trade)

    monkeypatch.setattr(lifecycle, "reconcile_trade", spy)
    start = len(wire.requests)
    recover(settings)
    before_reconcile = [p.rsplit("/", 1)[-1] for _, p in seen["requests"][start:]]
    assert "exchangeInfo" in before_reconcile  # fresh market read happened BEFORE reconcile_trade ran


def test_an_exception_while_using_cached_data_drops_the_entry(monkeypatch):
    wire, settings, account_id = rig(monkeypatch)
    one_pass(wire, settings)
    assert recovery_cache.get_markets("futures", True) is not None
    boom = {"n": 0}
    real = venue.Venue.prepare

    async def failing(self, *, managing=False):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("cached data broke")
        return await real(self, managing=managing)

    monkeypatch.setattr(venue.Venue, "prepare", failing)
    names_seen = names(one_pass(wire, settings))
    assert boom["n"] == 2  # the failed cached prepare, then a fresh one
    assert "exchangeInfo" in names_seen  # the fresh prepare re-read the markets
    assert recovery_cache.get_markets("futures", True) is not None  # and the healthy result stored a new entry


def test_a_failure_in_the_check_itself_drops_the_entry(monkeypatch):
    wire, settings, account_id = rig(monkeypatch)
    one_pass(wire, settings)
    assert recovery_cache.get_markets("futures", True) is not None

    async def broken(ctx, trade, before_reconcile=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(exchange_target, "light_check", broken)
    try:
        recover(settings)
    except Exception:  # noqa: BLE001
        pass
    assert recovery_cache.get_markets("futures", True) is None


def test_the_cache_holds_no_client_and_no_credential(monkeypatch):
    wire, settings, account_id = rig(monkeypatch)
    one_pass(wire, settings)
    blob = repr(recovery_cache._MARKETS) + repr(recovery_cache._BRACKETS)
    assert DEMO_KEY not in blob and "synthetic" not in blob


def test_a_ttl_constant_exists_and_is_ten_minutes():
    assert recovery_cache.CACHE_TTL_SECONDS == 600.0
