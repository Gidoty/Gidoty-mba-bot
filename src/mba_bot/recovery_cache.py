"""Public market data and leverage brackets carried between recovery passes, so a healthy pass costs two exchange requests (open conditional orders and the position read).

Why: every pass builds a NEW exchange client (no client and no decrypted credential is kept alive between passes). A new client has no markets and no leverage brackets, so ccxt fetches both before
the position read: one `exchangeInfo` request (`load_markets`) and one `leverageBracket` request (`fetch_positions` -> `fetch_positions_risk` -> `load_leverage_brackets` when
`options['leverageBrackets']` is None). Both answers change rarely, so they are kept in memory for CACHE_TTL_SECONDS and injected into the next pass's new client.

What is kept, and nothing else:
  * the client's market list (derived from exchangeInfo), per (market type, environment). Demo and live never share an entry. No account data is in it.
  * the leverage brackets of ONE symbol, per (account id, environment, symbol). One account never reads another account's entry.
No client, key, secret or signature is stored here.

The cache serves only the read-only healthy pass. Any path that can place or cancel an order (reconcile, the leftover sweep, a trade that is not healthy) runs on a fresh load. Any exception while cached data is in use
drops that entry (trader._check_targets_environment). The account-mode cache (venue.MODE_CACHE_SECONDS) is separate and unchanged."""
from __future__ import annotations

import time

CACHE_TTL_SECONDS = 600.0

_MARKETS: dict[tuple[str, bool], tuple[float, list]] = {}
_BRACKETS: dict[tuple[int, bool, str], tuple[float, object]] = {}


def _now() -> float:
    return time.monotonic()


def _fresh(stamp: float) -> bool:
    return (_now() - stamp) < CACHE_TTL_SECONDS


def get_markets(market_type: str, is_demo: bool) -> list | None:
    entry = _MARKETS.get((market_type, bool(is_demo)))
    if entry is None:
        return None
    if not _fresh(entry[0]):
        _MARKETS.pop((market_type, bool(is_demo)), None)
        return None
    return entry[1]


def put_markets(market_type: str, is_demo: bool, markets: list) -> None:
    _MARKETS[(market_type, bool(is_demo))] = (_now(), list(markets))


def get_brackets(account_id: int, is_demo: bool, symbol: str):
    key = (account_id, bool(is_demo), symbol)
    entry = _BRACKETS.get(key)
    if entry is None:
        return None
    if not _fresh(entry[0]):
        _BRACKETS.pop(key, None)
        return None
    return entry[1]


def put_brackets(account_id: int, is_demo: bool, symbol: str, brackets) -> None:
    _BRACKETS[(account_id, bool(is_demo), symbol)] = (_now(), brackets)


def drop(account_id: int, market_type: str, is_demo: bool, symbol: str | None = None) -> None:
    """Forget what a failing pass used: this environment's markets and the symbol's brackets of this account."""
    _MARKETS.pop((market_type, bool(is_demo)), None)
    if symbol is None:
        for key in [k for k in _BRACKETS if k[0] == account_id and k[1] == bool(is_demo)]:
            _BRACKETS.pop(key, None)
    else:
        _BRACKETS.pop((account_id, bool(is_demo), symbol), None)


def clear() -> None:
    _MARKETS.clear()
    _BRACKETS.clear()
