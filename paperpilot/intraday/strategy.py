"""Opening-range breakout (long only) and the 9:45 scanner.

Rule, per session, for one symbol:

1. Opening range (OR): the bars from 09:30 for ``range_minutes`` (default 15).
   OR high / OR low are their highest high / lowest low.
2. Entry: the first bar starting at or after the end of the OR, and before
   ``last_entry``, that *closes* above the OR high is the signal. The buy fills
   at the *next* bar's open (never at the signal bar's close), plus slippage.
3. Stop: the OR low. Checked on every bar from the entry bar on; a bar whose
   low touches the stop exits at the stop, or at that bar's open if it opened
   below the stop (a gap through the stop), less slippage.
4. Optional target: ``target_r`` times the initial risk above the entry. If
   the stop and the target are inside the same bar, the stop is assumed to have
   been hit first (conservative).
5. Time exit: at the open of the first bar at or after the session close minus
   ``exit_buffer_minutes`` (15:55, or 12:55 on 13:00 early-close days). Nothing
   is held overnight.

At most one trade per session.

Scanner (``pick``): at the end of the OR (09:45 New York by default) it ranks
the watchlist using only bars up to then plus earlier sessions:

- relative opening volume: OR volume / average OR volume over the previous
  ``lookback`` sessions
- gap: today's first open vs the previous session's last close
- filters: price >= ``min_price``, average daily dollar volume over the
  previous ``lookback`` sessions >= ``min_dollar_volume``, relative volume >=
  ``min_rel_volume``, gap >= ``min_gap``, and enough history

and picks the top one (or none). Later bars, and later sessions, cannot change
the pick.

Fallback (optional, off unless asked for): on a day the strict scan picks
nothing, ``fallback_scan`` re-ranks the same watchlist with only the history
and liquidity filters (price, average dollar volume) and takes the top one by
relative opening volume. The entry, stop and exit rules are the same. Fallback
picks are tagged ``"fallback"`` (strict ones ``"strict"``) so the two sets of
results can be compared separately. The strict rules themselves never change.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from paperpilot.exchange_calendar import REGULAR_OPEN, session_close
from paperpilot.intraday.bars import MinuteBar, SymbolData, at


@dataclass(frozen=True)
class RuleConfig:
    range_minutes: int = 15
    last_entry: time = time(12, 0)
    exit_buffer_minutes: int = 5
    target_r: float = 0.0  # 0 = no profit target, hold to the stop or the time exit

    def __post_init__(self):
        if not 1 <= self.range_minutes <= 120:
            raise ValueError("range_minutes must be between 1 and 120")
        if not 1 <= self.exit_buffer_minutes <= 60:
            raise ValueError("exit_buffer_minutes must be between 1 and 60")
        if self.target_r < 0:
            raise ValueError("target_r must be 0 (off) or positive")

    def or_end(self, d: date) -> datetime:
        return at(d, REGULAR_OPEN) + timedelta(minutes=self.range_minutes)

    def exit_time(self, d: date) -> datetime:
        return at(d, session_close(d)) - timedelta(minutes=self.exit_buffer_minutes)

    def entry_deadline(self, d: date) -> datetime:
        return min(at(d, self.last_entry), self.exit_time(d))


@dataclass(frozen=True)
class ScanConfig:
    lookback: int = 20
    min_history: int = 10
    min_price: float = 5.0
    min_dollar_volume: float = 20_000_000.0
    min_rel_volume: float = 1.5
    min_gap: float = 0.0


@dataclass(frozen=True)
class OpeningRange:
    high: float
    low: float
    volume: float
    first_open: float
    bars: int


def opening_range(bars: list[MinuteBar], d: date, rule: RuleConfig) -> OpeningRange | None:
    """OR from bars starting before the OR end; None without a 09:30 bar or with too few bars."""
    end = rule.or_end(d)
    rng = [b for b in bars if b.ts < end]
    if not rng or rng[0].ts != at(d, REGULAR_OPEN) or len(rng) < max(1, rule.range_minutes // 2):
        return None
    return OpeningRange(high=max(b.high for b in rng), low=min(b.low for b in rng),
                        volume=sum(b.volume for b in rng), first_open=rng[0].open, bars=len(rng))


@dataclass(frozen=True)
class Signal:
    """A planned entry: buy at ``fill_bar``'s open; the stop is the OR low."""

    symbol: str
    day: date
    signal_ts: datetime
    signal_close: float
    fill_index: int  # index into the day's bars
    or_high: float
    or_low: float


def signal_state(bar: MinuteBar, or_high: float, d: date, rule: RuleConfig) -> str:
    """Classify one *completed* minute bar for the entry rule (shared by backtest and live worker).

    "range": still inside the opening range (not eligible); "late": at or after the
    entry deadline, no more entries today; "signal": closed above the OR high and
    the next minute (the fill minute) is before the time exit; "none": otherwise.
    """
    if bar.ts < rule.or_end(d):
        return "range"
    if bar.ts >= rule.entry_deadline(d):
        return "late"
    if bar.close > or_high:
        return "signal" if bar.ts + timedelta(minutes=1) < rule.exit_time(d) else "late"
    return "none"


def find_entry(symbol: str, bars: list[MinuteBar], d: date, rule: RuleConfig) -> Signal | None:
    rng = opening_range(bars, d, rule)
    if rng is None:
        return None
    exit_at = rule.exit_time(d)
    for i, b in enumerate(bars):
        state = signal_state(b, rng.high, d, rule)
        if state == "range" or state == "none":
            continue
        if state == "late":
            return None
        j = i + 1
        if j >= len(bars) or bars[j].ts >= exit_at:
            return None
        return Signal(symbol, d, b.ts, b.close, j, rng.high, rng.low)
    return None


# --------------------------------------------------------------------------- scanner

@dataclass(frozen=True)
class Candidate:
    symbol: str
    rel_volume: float
    gap: float
    price: float
    dollar_volume: float


def _day_stats(data: SymbolData, x: date, rule: RuleConfig) -> tuple[float | None, float, float]:
    """(OR volume or None, dollar volume, last close) for a whole past session, cached."""
    key = ("stats", rule.range_minutes, x)
    if key not in data.cache:
        bars = data.days[x]
        rng = opening_range(bars, x, rule)
        data.cache[key] = (rng.volume if rng else None, sum(b.close * b.volume for b in bars), bars[-1].close)
    return data.cache[key]


def _history(data: SymbolData, d: date, lookback: int, rule: RuleConfig) -> tuple[list[float], list[float], float | None]:
    """(OR volumes, daily dollar volumes, previous close) from the ``lookback`` sessions before ``d``."""
    dates = data.dates
    prior = dates[max(0, bisect_left(dates, d) - lookback): bisect_left(dates, d)]
    stats = [_day_stats(data, x, rule) for x in prior]
    or_vols = [s[0] for s in stats if s[0] is not None]
    dollar_vols = [s[1] for s in stats]
    prev_close = stats[-1][2] if stats else None
    return or_vols, dollar_vols, prev_close


def evaluate_candidate(symbol: str, rng: OpeningRange, last_price: float, or_vols: list[float],
                       dollar_vols: list[float], prev_close: float | None, scan: ScanConfig) -> Candidate | None:
    """Scanner filters and score for one symbol (shared by backtest and live worker)."""
    if len(or_vols) < scan.min_history or prev_close is None or not dollar_vols:
        return None
    avg_or = sum(or_vols) / len(or_vols)
    rel = rng.volume / avg_or if avg_or > 0 else 0.0
    gap = rng.first_open / prev_close - 1.0
    dv = sum(dollar_vols) / len(dollar_vols)
    if (last_price >= scan.min_price and dv >= scan.min_dollar_volume
            and rel >= scan.min_rel_volume and gap >= scan.min_gap):
        return Candidate(symbol, rel, gap, last_price, dv)
    return None


def rank(found: list[Candidate]) -> list[Candidate]:
    return sorted(found, key=lambda c: (-c.rel_volume, c.symbol))


def candidates(universe: dict[str, SymbolData], d: date, rule: RuleConfig, scan: ScanConfig) -> list[Candidate]:
    out = []
    end = rule.or_end(d)
    for sym in sorted(universe):
        data = universe[sym]
        bars = data.days.get(d)
        if not bars:
            continue
        visible = [b for b in bars if b.ts < end]  # only what is known at the scan time
        rng = opening_range(visible, d, rule)
        if rng is None:
            continue
        or_vols, dollar_vols, prev_close = _history(data, d, scan.lookback, rule)
        c = evaluate_candidate(sym, rng, visible[-1].close, or_vols, dollar_vols, prev_close, scan)
        if c is not None:
            out.append(c)
    return rank(out)


def pick(universe: dict[str, SymbolData], d: date, rule: RuleConfig, scan: ScanConfig) -> Candidate | None:
    found = candidates(universe, d, rule, scan)
    return found[0] if found else None


# --------------------------------------------------------------------------- fallback

PICK_STRICT = "strict"
PICK_FALLBACK = "fallback"


def fallback_scan(scan: ScanConfig) -> ScanConfig:
    """The looser fallback scan: the same history, price and dollar-volume filters,
    with no minimum relative opening volume and no minimum gap. Ranking is unchanged."""
    return replace(scan, min_rel_volume=0.0, min_gap=float("-inf"))


def pick_with_fallback(universe: dict[str, SymbolData], d: date, rule: RuleConfig, scan: ScanConfig,
                       fallback: bool) -> tuple[Candidate | None, str | None]:
    """(pick, PICK_STRICT | PICK_FALLBACK | None). The strict pick always wins; the
    fallback is tried only when ``fallback`` is on and the strict scan found nothing."""
    c = pick(universe, d, rule, scan)
    if c is not None:
        return c, PICK_STRICT
    if fallback:
        c = pick(universe, d, rule, fallback_scan(scan))
        if c is not None:
            return c, PICK_FALLBACK
    return None, None
