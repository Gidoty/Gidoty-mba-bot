"""The take-profit layer's decisions (docs/safety/take_profit_management.md). Pure: no I/O, no clock, no database, no exchange.

What it decides: which mode applies to which kind of trade, whether a config is valid, where each level's target sits, how the closed quantity is split across the levels under the exchange minimums, whether a level has
been reached, where the stop goes after it, and how funding is shared between the parts. The caller (take_profit_run.py) does the reading and the writing; the exchange calls stay in lifecycle.py.

The layer never opens a position and never reads or writes an entry rule.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

from .profit_protect import is_better

# --- modes and trade kinds -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------

MODE_OFF, MODE_OBSERVE, MODE_PAPER, MODE_LIVE = "off", "observe", "paper", "live"
MODES = (MODE_OFF, MODE_OBSERVE, MODE_PAPER, MODE_LIVE)
KIND_PAPER, KIND_DEMO, KIND_LIVE = "paper", "demo", "live"

DO_NOTHING, DO_OBSERVE, DO_EXECUTE = "none", "observe", "execute"


def kind_of(*, is_paper: bool, is_demo: bool) -> str:
    """The kind of a trade: a PAPER trade is simulated, a DEMO trade uses real orders on Binance Demo Trading, anything else is LIVE."""
    if is_paper:
        return KIND_PAPER
    return KIND_DEMO if is_demo else KIND_LIVE


def mode_for(mode: str, live_enabled: bool, kind: str) -> str:
    """What the layer may do for a trade of this kind: DO_NOTHING, DO_OBSERVE (write a journal line, send nothing) or DO_EXECUTE (orders and stop moves).
    off: nothing. observe: journal only, for every kind. paper: PAPER and DEMO execute, LIVE only journals. live: PAPER and DEMO execute, LIVE executes only when the owner's separate switch is on.
    An unknown mode or kind is DO_NOTHING (a typo can never switch anything on)."""
    if mode not in MODES or kind not in (KIND_PAPER, KIND_DEMO, KIND_LIVE) or mode == MODE_OFF:
        return DO_NOTHING
    if mode == MODE_OBSERVE:
        return DO_OBSERVE
    if kind in (KIND_PAPER, KIND_DEMO):
        return DO_EXECUTE
    return DO_EXECUTE if (mode == MODE_LIVE and live_enabled is True) else DO_OBSERVE


# --- configuration -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

STOP_NONE, STOP_BREAKEVEN, STOP_PREVIOUS, STOP_TRAIL = "none", "breakeven", "previous_level", "trail"
STOP_ACTIONS = (STOP_NONE, STOP_BREAKEVEN, STOP_PREVIOUS, STOP_TRAIL)
MAX_LEVELS = 5


class ConfigError(ValueError):
    """The config is not valid; the message says which field and why (never contains anything but the offending field name and a bound)."""


@dataclass(frozen=True)
class Level:
    target: float
    close_pct: float
    stop_action: str


@dataclass(frozen=True)
class Config:
    target_kind: str  # "r" (multiples of the initial risk) or "pct" (percent of the entry price)
    levels: tuple[Level, ...]
    trail_atr: float = 2.0
    trail_floor_r: float = 0.5

    def to_json(self) -> str:
        return json.dumps({"target_kind": self.target_kind, "trail_atr": self.trail_atr, "trail_floor_r": self.trail_floor_r,
                           "levels": [{"target": l.target, "close_pct": l.close_pct, "stop_action": l.stop_action} for l in self.levels]}, separators=(",", ":"))


_R_BOUNDS = (0.1, 50.0)
_PCT_BOUNDS = (0.1, 200.0)
_KEYS = {"target_kind", "levels", "trail_atr", "trail_floor_r"}
_LEVEL_KEYS = {"target", "close_pct", "stop_action"}


def _num(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ConfigError(f"{name} must be a finite number")
    return float(value)


def validate_config(obj) -> Config:
    """Build a Config from a dict, or raise ConfigError. Nothing is half-applied: any problem refuses the whole config. Rules: 1 to 5 levels; targets strictly increasing and inside the bounds of their kind;
    every close_pct 0 to 100 and, for all levels but the last, summing to at most 100 (the last level closes whatever remains, so its close_pct is ignored and stored as 0); trail_atr 0.5 to 20; trail_floor_r 0 to 10;
    unknown keys refused."""
    if not isinstance(obj, dict):
        raise ConfigError("config must be an object")
    extra = set(obj) - _KEYS
    if extra:
        raise ConfigError("unknown field: " + sorted(extra)[0])
    kind = obj.get("target_kind", "r")
    if kind not in ("r", "pct"):
        raise ConfigError("target_kind must be r or pct")
    raw = obj.get("levels")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_LEVELS:
        raise ConfigError(f"levels must be a list of 1 to {MAX_LEVELS}")
    lo, hi = _R_BOUNDS if kind == "r" else _PCT_BOUNDS
    levels: list[Level] = []
    prev = None
    closed = 0.0
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"level {i} must be an object")
        extra = set(item) - _LEVEL_KEYS
        if extra:
            raise ConfigError(f"level {i}: unknown field {sorted(extra)[0]}")
        target = _num(item.get("target"), f"level {i} target")
        if not lo <= target <= hi:
            raise ConfigError(f"level {i} target must be {lo} to {hi}")
        if prev is not None and not target > prev:
            raise ConfigError(f"level {i} target must be above level {i - 1}")
        pct = _num(item.get("close_pct", 0.0), f"level {i} close_pct")
        if not 0.0 <= pct <= 100.0:
            raise ConfigError(f"level {i} close_pct must be 0 to 100")
        action = item.get("stop_action", STOP_NONE)
        if action not in STOP_ACTIONS:
            raise ConfigError(f"level {i} stop_action must be one of " + ", ".join(STOP_ACTIONS))
        last = i == len(raw)
        if not last:
            closed += pct
        levels.append(Level(target=target, close_pct=0.0 if last else pct, stop_action=action))
        prev = target
    if closed > 100.0 + 1e-9:
        raise ConfigError("the closed percentages must sum to at most 100")
    trail_atr = _num(obj.get("trail_atr", 2.0), "trail_atr")
    floor_r = _num(obj.get("trail_floor_r", 0.5), "trail_floor_r")
    if not 0.5 <= trail_atr <= 20.0:
        raise ConfigError("trail_atr must be 0.5 to 20")
    if not 0.0 <= floor_r <= 10.0:
        raise ConfigError("trail_floor_r must be 0 to 10")
    return Config(target_kind=kind, levels=tuple(levels), trail_atr=trail_atr, trail_floor_r=floor_r)


def parse_config(text: str | None) -> Config:
    """validate_config on JSON text (ConfigError on bad JSON too)."""
    try:
        return validate_config(json.loads(text or ""))
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("config is not valid JSON") from exc


def _preset(kind: str, rows: list[tuple[float, float, str]], **kw) -> Config:
    return validate_config({"target_kind": kind, "levels": [{"target": t, "close_pct": p, "stop_action": a} for t, p, a in rows], **kw})


# Provisional examples, UNTUNED: chosen for readability, not from any result.
PRESETS: dict[str, Config] = {
    "example_five_step": _preset("r", [(1, 30, STOP_BREAKEVEN), (2, 25, STOP_PREVIOUS), (3, 20, STOP_PREVIOUS), (4, 15, STOP_PREVIOUS), (5, 0, STOP_PREVIOUS)]),
    "example_three_step": _preset("r", [(1, 40, STOP_BREAKEVEN), (2, 30, STOP_PREVIOUS), (3, 0, STOP_TRAIL)]),
    "example_two_step": _preset("r", [(1.5, 50, STOP_BREAKEVEN), (3, 0, STOP_PREVIOUS)]),
    "full_close_1r": _preset("r", [(1, 0, STOP_NONE)]),  # one level: when the price reaches 1 R the whole position is closed (the last level closes whatever remains), then the strategy waits for its next signal. Never the default.
    "example_protect_only": _preset("r", [(1, 0, STOP_BREAKEVEN), (2, 0, STOP_PREVIOUS), (3, 0, STOP_TRAIL), (50, 0, STOP_TRAIL)]),  # no part is closed; the last level (50 R, the largest allowed) is never reached in practice
}


def preset(name: str) -> Config | None:
    return PRESETS.get((name or "").strip())


# --- targets, quantities ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def risk_distance(entry: float, initial_stop: float | None) -> float | None:
    """R: the distance from the entry to the INITIAL stop; None when it cannot be measured."""
    if initial_stop is None or not entry > 0:
        return None
    r = abs(entry - initial_stop)
    return r if r > 0 else None


def target_price(side: str, entry: float, r: float | None, cfg: Config, level: Level) -> float | None:
    """The price of a level's target, or None when an R target cannot be measured."""
    sign = 1.0 if side == "long" else -1.0
    if cfg.target_kind == "pct":
        return entry * (1.0 + sign * level.target / 100.0)
    if r is None:
        return None
    return entry + sign * level.target * r


def floor_step(value: float, step: float) -> float:
    if not step > 0:
        return value
    return math.floor(round(value / step, 9)) * step


@dataclass(frozen=True)
class Planned:
    level: int
    qty: float  # quantity to close at this level; 0 for the last level (it closes what remains) and for a protection-only level
    state: str  # "pending" | "merged"
    reason: str | None


def plan_quantities(original: float, cfg: Config, prices: list[float], *, step: float, min_qty: float, min_notional: float | None) -> list[Planned]:
    """Split the ORIGINAL quantity across the levels by close_pct, rounded down to the step. A level below the minimum quantity, or whose notional at its target price is below the minimum notional, is merged into
    the next level (state "merged"; the next level's quantity carries it). The last level never merges forward: it closes whatever remains at execution."""
    out: list[Planned] = []
    carry = 0.0
    n = len(cfg.levels)
    for i, (lv, price) in enumerate(zip(cfg.levels, prices), start=1):
        if i == n:
            out.append(Planned(i, 0.0, "pending", None))
            continue
        if lv.close_pct <= 0 and carry <= 0:
            out.append(Planned(i, 0.0, "pending", "protect_only"))
            continue
        total = floor_step(original * lv.close_pct / 100.0, step) + carry
        below_qty = total < max(min_qty, step if step > 0 else 0.0) or total <= 0
        below_notional = min_notional is not None and total * price < min_notional
        if below_qty or below_notional:
            carry = total
            out.append(Planned(i, 0.0, "merged", "below_minimum"))
            continue
        carry = 0.0
        out.append(Planned(i, floor_step(total, step), "pending", None))
    return out


def remainder_too_small(position_after: float, price: float, *, min_qty: float, min_notional: float | None) -> bool:
    """True when what would be left after a partial close can be neither closed nor protected on its own (below the minimum quantity or notional) and so the whole position must be closed at this level."""
    if position_after <= 0:
        return False
    if position_after < min_qty:
        return True
    return min_notional is not None and position_after * price < min_notional


def partial_quantity(*, planned: float, expected_remaining: float, position: float, step: float) -> float:
    """What to send: the planned quantity, never more than the bot expects to hold and never more than the exchange-confirmed position, rounded down to the step."""
    return floor_step(max(0.0, min(planned, expected_remaining, position)), step)


# --- triggers and stops ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def level_reached(side: str, *, price: float, peak: float | None, target: float, floor_price: float) -> tuple[bool, bool]:
    """(reached, late). Reached when the price is at or beyond the target. Late: only the best price has reached the target (a spike between two rounds) and the price is still beyond `floor_price` (the entry plus
    the cost buffer), so a close now is still a net gain; the fill is at the market of that moment, not at the target."""
    if not (price > 0 and target > 0):
        return False, False
    if not is_better(side, target, price):  # price at or beyond the target
        return True, False
    if peak is not None and not is_better(side, target, peak) and is_better(side, price, floor_price):
        return True, True
    return False, False


def breakeven_level(side: str, entry: float, buffer: float) -> float:
    return entry + max(0.0, buffer) if side == "long" else entry - max(0.0, buffer)


def stop_level(side: str, action: str, *, index: int, targets: list[float], entry: float, buffer: float, peak: float | None, atr: float | None, r: float | None, cfg: Config) -> float | None:
    """The level the stop should move to after level `index` (1 based), or None for no action. The caller moves the stop only if it is better than the one that rests (lifecycle.move_stop refuses anything else)."""
    if action == STOP_NONE:
        return None
    if action == STOP_BREAKEVEN:
        return breakeven_level(side, entry, buffer)
    if action == STOP_PREVIOUS:
        return breakeven_level(side, entry, buffer) if index <= 1 else targets[index - 2]
    if action == STOP_TRAIL:
        if peak is None:
            return None
        dist = max(cfg.trail_atr * atr if atr and atr > 0 else 0.0, cfg.trail_floor_r * r if r and r > 0 else 0.0)
        if not dist > 0:
            return None
        return peak - dist if side == "long" else peak + dist
    return None


# --- records ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def allocate_funding(total_signed: float | None, mark_prev: float | None, qty_before: float, part_qty: float) -> tuple[float | None, float | None]:
    """(funding for this part, new mark). Funding is signed from the account's side (negative = paid). Between two take-profit events the open quantity is constant, so the funding that accrued since the last
    mark belongs to `qty_before`; the part closed now takes its share by quantity, and the final close takes whatever is left. None when the funding could not be read: nothing is guessed."""
    if total_signed is None or qty_before <= 0:
        return None, mark_prev
    delta = total_signed - (mark_prev or 0.0)
    return delta * min(1.0, part_qty / qty_before), total_signed


def part_result(side: str, entry: float, price: float, qty: float, fee_quote: float | None, funding: float | None) -> tuple[float, float | None]:
    """(gross, net) of one part. Net is None unless both the fee and the funding are known."""
    gross = (price - entry) * qty if side == "long" else (entry - price) * qty
    if fee_quote is None or funding is None:
        return gross, None
    return gross, gross - fee_quote + funding


def journal_line(*, mode: str, kind: str, trade: str, level: int, what: str, **fields) -> str:
    """One journal line (key=value, no customer data, no key, no order response): `take_profit mode=observe kind=live trade=ab12cd34 level=2 what=would_close qty=0.3 ...`."""
    parts = [f"take_profit mode={mode} kind={kind} trade={trade[:8]} level={level} what={what}"]
    for k, v in fields.items():
        parts.append(f"{k}={v:.8g}" if isinstance(v, float) else f"{k}={v}")
    return " ".join(parts)
