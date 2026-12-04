"""Shared fixtures."""
import logging

import pytest


@pytest.fixture
def keep_logging():
    """alembic's env.py calls logging.config.fileConfig, which disables every existing logger and replaces the root handlers. Put the
    logging state back afterwards so tests that run later (log-safety and scheduler tests) still see their loggers."""
    root = logging.getLogger()
    state = {name: (lg.disabled, lg.level, lg.propagate, list(lg.handlers)) for name, lg in logging.root.manager.loggerDict.items() if isinstance(lg, logging.Logger)}
    root_state = (root.level, list(root.handlers))
    yield
    for name, (disabled, level, propagate, handlers) in state.items():
        lg = logging.getLogger(name)
        lg.disabled, lg.level, lg.propagate, lg.handlers = disabled, level, propagate, handlers
    root.setLevel(root_state[0])
    root.handlers = root_state[1]


@pytest.fixture(autouse=True)
def _clear_tiers_cache():
    """The last known good Binance bracket table is kept per account and symbol in memory; no test may see another test's table."""
    from mba_bot import exchange

    exchange.clear_tiers_cache()
    yield


@pytest.fixture(autouse=True)
def _clear_recovery_cache():
    """Market data and brackets carried between recovery passes (recovery_cache.py) live in process memory; no test may see another test's entries."""
    from mba_bot import recovery_cache

    recovery_cache.clear()
    yield
    recovery_cache.clear()


@pytest.fixture(autouse=True)
def _no_bnb_price_network():
    """A commission paid in BNB is valued from a PUBLIC BNBUSDT candle (fee_value). No test may reach the network for it: by default the candle read fails (the commission stays unvalued, as before this feature);
    a test that wants a price replaces `fee_value._fetch_close`. The per-minute cache is emptied for every test. (No `monkeypatch` here: its teardown order must not change other autouse fixtures.)"""
    from mba_bot import fee_value

    async def no_network(minute_ms):
        raise ConnectionError("no network in tests")

    original = fee_value._fetch_close
    fee_value.clear_cache()
    fee_value._fetch_close = no_network
    yield
    fee_value._fetch_close = original
    fee_value.clear_cache()
