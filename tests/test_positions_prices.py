"""GET /api/account/positions (now with the initial stop) and GET /api/account/positions/prices, the data the Positions page needs to show every open trade with its pair, price move and result in R.
Read only: public market data, no key, no order. PROVES: every open trade comes back with its pair and initial stop; the price route asks one ticker per pair and shares it for 10 seconds; a pair whose price
cannot be read is null and the route still answers 200; another customer's pairs are never listed. DOES NOT PROVE what Binance answers."""
from __future__ import annotations

import time

import pytest
from test_account_live_data_endpoints import TestClient, _patch_exchange_client, _signup_with_account, app, session_scope  # noqa: F401

from mba_bot.api.routers import account as account_api
from mba_bot.models import Customer, Trade


class Ticker:
    def __init__(self, prices=None, fail=()):
        self.prices, self.fail, self.asked, self.built, self.closed = prices or {}, set(fail), [], 0, 0

    async def fetch_ticker(self, symbol):
        self.asked.append(symbol)
        if symbol in self.fail:
            raise RuntimeError("down")
        return {"last": self.prices.get(symbol)}

    async def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def fresh_cache():
    account_api._PRICE_CACHE.clear()
    yield
    account_api._PRICE_CACHE.clear()


def add_trade(email, pair, side="long", entry=100.0, stop=95.0, initial=95.0, qty=2.0):
    with session_scope() as s:
        c = s.query(Customer).filter(Customer.email == email).one()
        s.add(Trade(account_id=c.account.id, side=side, is_paper=True, entry_price=entry, quantity=qty, stop_loss_price=stop, initial_stop_price=initial, status="open", pair=pair))


def test_positions_list_every_open_trade_with_its_pair_and_initial_stop():
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pp1@example.com")
        add_trade("pp1@example.com", "BTC/USDT", initial=90.0, stop=99.0)
        add_trade("pp1@example.com", "ETH/USDT", side="short", entry=50.0, stop=52.0, initial=55.0)
        body = client.get("/api/account/positions").json()
        got = {t["pair"]: t for t in body["trades"]}
        assert body["open_count"] == 2 and set(got) == {"BTC/USDT", "ETH/USDT"}
        assert got["BTC/USDT"]["initial_stop_price"] == 90.0 and got["BTC/USDT"]["stop_loss_price"] == 99.0
        assert got["ETH/USDT"]["side"] == "short" and got["ETH/USDT"]["initial_stop_price"] == 55.0


def test_a_row_without_an_initial_stop_comes_back_null():
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pp2@example.com")
        add_trade("pp2@example.com", "BTC/USDT", initial=None)
        assert client.get("/api/account/positions").json()["trades"][0]["initial_stop_price"] is None


def test_the_price_route_asks_one_ticker_per_pair_and_shares_it_for_ten_seconds(monkeypatch):
    t = Ticker({"BTC/USDT": 110.0, "ETH/USDT": 48.0})
    _patch_exchange_client(monkeypatch, t)
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pp3@example.com")
        add_trade("pp3@example.com", "BTC/USDT")
        add_trade("pp3@example.com", "ETH/USDT", side="short")
        r = client.get("/api/account/positions/prices")
        assert r.status_code == 200 and r.json() == {"prices": {"BTC/USDT": 110.0, "ETH/USDT": 48.0}}
        assert sorted(t.asked) == ["BTC/USDT", "ETH/USDT"] and t.closed == 1
        assert client.get("/api/account/positions/prices").json() == r.json() and len(t.asked) == 2   # the second call used the cache
        for k in list(account_api._PRICE_CACHE):                                                       # after 10 seconds it asks again
            price, _ = account_api._PRICE_CACHE[k]
            account_api._PRICE_CACHE[k] = (price, time.monotonic() - 11.0)
        client.get("/api/account/positions/prices")
        assert len(t.asked) == 4


def test_a_pair_whose_price_cannot_be_read_is_null_and_the_route_still_answers(monkeypatch):
    t = Ticker({"BTC/USDT": 110.0}, fail=("ETH/USDT",))
    _patch_exchange_client(monkeypatch, t)
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pp4@example.com")
        add_trade("pp4@example.com", "BTC/USDT")
        add_trade("pp4@example.com", "ETH/USDT")
        r = client.get("/api/account/positions/prices")
        assert r.status_code == 200 and r.json() == {"prices": {"BTC/USDT": 110.0, "ETH/USDT": None}}


def test_the_route_lists_only_the_customers_own_pairs_and_needs_no_key(monkeypatch):
    built = []

    def build(**kw):
        built.append(kw)
        return Ticker({"BTC/USDT": 101.0})

    monkeypatch.setattr(account_api.exchange, "build_exchange_client", build)
    with TestClient(app, base_url="https://testserver") as a, TestClient(app, base_url="https://testserver") as b:
        _signup_with_account(a, "pp5a@example.com")
        _signup_with_account(b, "pp5b@example.com")
        add_trade("pp5a@example.com", "BTC/USDT")
        add_trade("pp5b@example.com", "XRP/USDT")
        assert a.get("/api/account/positions/prices").json() == {"prices": {"BTC/USDT": 101.0}}
        assert built and all(kw["api_key"] == "" and kw["api_secret"] == "" and kw["sandbox"] is False for kw in built)


def test_no_open_trade_means_no_ticker_call(monkeypatch):
    t = Ticker({})
    _patch_exchange_client(monkeypatch, t)
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pp6@example.com")
        assert client.get("/api/account/positions/prices").json() == {"prices": {}} and t.asked == []
