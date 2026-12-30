"""Offline scanner parity harness for issue #45.

Compares the live 09:45 scan (``live.do_scan``) with the backtest scanner
(``strategy.candidates`` / ``pick_with_fallback``) on the same sanitized
one-minute bars. The live path is fed 15-minute history aggregated from those
minutes, matching how ``do_scan`` reads Alpaca. Production scan, ranking,
eligibility and backtest decisions are not changed.

    python -m research.scanner_parity
    python -m research.scanner_parity --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from paperpilot.exchange_calendar import REGULAR_OPEN, is_session, session_close, sessions_between
from paperpilot.intraday import live
from paperpilot.intraday.bars import MinuteBar, SymbolData, at, group_bars
from paperpilot.intraday.cli import DEFAULT_WATCHLIST
from paperpilot.intraday.strategy import (
    PICK_FALLBACK, PICK_STRICT, Candidate, RuleConfig, ScanConfig, candidates, evaluate_candidate,
    fallback_scan, find_entry, opening_range, pick_with_fallback, rank, _history,
)

ROOT = Path(__file__).resolve().parent.parent
# Frozen before any #14 wide-universe evaluation. This is main at the start of #45.
BASELINE_COMMIT = "3bb2bbaf4f6f1c6b6e9a5a66e60278a460cbcd1f"
FIXTURE_DAY = date(2026, 12, 22)       # Tuesday, regular close
HALF_DAY = date(2026, 12, 24)          # Thursday, 13:00 close
WATCHLIST = ("SPY", "AAA", "BBB")
HISTORY_SESSIONS = 25
OR_MINUTES = 15
ACCOUNT = "PA1234"                    # fixture paper account, not a real credential
SOURCE_FEED = "fixture-1min"
AS_OF_SCAN = time(9, 45)

# Reason classes used by the harness. Production code does not emit all of these;
# they distinguish unavailable data from a failed filter for the #15 journal design.
UNAVAILABLE = "unavailable_data"
DENIED = "denied_data"
INCOMPLETE_OR = "incomplete_opening_range"
INSUFFICIENT_HISTORY = "insufficient_history"
FAILED_PRICE = "failed_filter_price"
FAILED_DOLLAR = "failed_filter_dollar_volume"
FAILED_REL = "failed_filter_rel_volume"
FAILED_GAP = "failed_filter_gap"
INELIGIBLE = "ineligible_asset"
QUALIFIED = "qualified"
STALE_SIGNAL = "stale_signal"
NO_PICK = "no_pick"


def utc(d: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return at(d, time(hh, mm, ss)).astimezone(timezone.utc)


def git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def config_id(rule: RuleConfig, scan: ScanConfig, watchlist: tuple[str, ...], fallback: bool) -> str:
    payload = {
        "rule": asdict(rule),
        "scan": asdict(scan),
        "watchlist": list(watchlist),
        "fallback": fallback,
        "baseline_commit": BASELINE_COMMIT,
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def baseline_inputs() -> dict[str, Any]:
    """Inputs frozen for #45, before #14 wide-universe evaluation."""
    rule, scan = RuleConfig(), ScanConfig()
    return {
        "baseline_commit": BASELINE_COMMIT,
        "rule": asdict(rule),
        "scan": asdict(scan),
        "watchlist_live_default": list(live.WorkerConfig(expected_account=ACCOUNT).watchlist),
        "watchlist_backtest_default": list(DEFAULT_WATCHLIST),
        "fixture_watchlist": list(WATCHLIST),
        "worker_fallback_default": live.WorkerConfig(expected_account=ACCOUNT).fallback_pick,
        "paper_fallback_note": "deployed paper worker uses aws_worker.PAPER_FALLBACK_DEFAULT; not changed here",
        "config_id_strict": config_id(rule, scan, WATCHLIST, False),
        "config_id_fallback": config_id(rule, scan, WATCHLIST, True),
        "source_feed": SOURCE_FEED,
        "scan_as_of": "09:45 America/New_York",
    }


# --------------------------------------------------------------------------- bars

def prior_sessions(day: date, n: int) -> list[date]:
    out: list[date] = []
    d = day
    while len(out) < n:
        d -= timedelta(days=1)
        if is_session(d):
            out.append(d)
    return list(reversed(out))


def minute_bar(ts: datetime, price: float, volume: float, *, drift: float = 0.0) -> MinuteBar:
    close = price + drift
    high = max(price, close) + 0.05
    low = min(price, close) - 0.05
    return MinuteBar(ts, price, high, low, close, volume)


def session_minutes(d: date, *, price: float = 100.0, volume: float = 10_000.0,
                    drift_per_minute: float = 0.0, start: time | None = None,
                    skip: set[time] | None = None, or_volume: float | None = None,
                    last_n: int | None = None) -> list[MinuteBar]:
    """Regular-hours one-minute bars. ``skip`` drops those start times."""
    skip = skip or set()
    start = start or REGULAR_OPEN
    bars: list[MinuteBar] = []
    t = at(d, start)
    end = at(d, session_close(d))
    i = 0
    px = price
    while t < end:
        if t.time() not in skip:
            vol = volume
            if or_volume is not None and t < at(d, REGULAR_OPEN) + timedelta(minutes=OR_MINUTES):
                vol = or_volume / OR_MINUTES
            drift = drift_per_minute
            bars.append(minute_bar(t, px, vol, drift=drift))
            px = px + drift
        t += timedelta(minutes=1)
        i += 1
        if last_n is not None and i >= last_n:
            break
    return bars


def aggregate_15min(bars: list[MinuteBar]) -> list[MinuteBar]:
    """Alpaca-style 15-minute bars: clock buckets, close = last minute, volume = sum."""
    buckets: dict[datetime, list[MinuteBar]] = {}
    for b in bars:
        minute = b.ts.hour * 60 + b.ts.minute
        start_min = (minute // 15) * 15
        key = b.ts.replace(hour=start_min // 60, minute=start_min % 60, second=0, microsecond=0)
        buckets.setdefault(key, []).append(b)
    out = []
    for ts in sorted(buckets):
        chunk = buckets[ts]
        out.append(MinuteBar(
            ts, chunk[0].open, max(x.high for x in chunk), min(x.low for x in chunk),
            chunk[-1].close, sum(x.volume for x in chunk),
        ))
    return out


def to_symbol_data(symbol: str, days: dict[date, list[MinuteBar]]) -> SymbolData:
    bars = [b for d in sorted(days) for b in days[d]]
    return group_bars(symbol, bars, synthetic=True)


# --------------------------------------------------------------------------- fixtures

@dataclass
class Fixture:
    name: str
    day: date
    days: dict[str, dict[date, list[MinuteBar]]]
    watchlist: tuple[str, ...] = WATCHLIST
    assets: dict[str, dict] = field(default_factory=dict)
    fallback: bool = False
    scan: ScanConfig = field(default_factory=ScanConfig)
    rule: RuleConfig = field(default_factory=RuleConfig)
    denied: bool = False
    data_status: str = "ok"
    notes: str = ""
    post_scan_bars: dict[str, list[MinuteBar]] = field(default_factory=dict)


def _default_assets(watchlist: tuple[str, ...]) -> dict[str, dict]:
    return {s: {"tradable": True, "fractionable": True} for s in watchlist}


def _history_and_today(*, day: date, drift: float, today_or: dict[str, float],
                       today_gap: dict[str, float] | None = None,
                       mutate: Callable[[str, date, list[MinuteBar]], list[MinuteBar]] | None = None,
                       hist_volume: float = 10_000.0,
                       ) -> dict[str, dict[date, list[MinuteBar]]]:
    today_gap = today_gap or {}
    hist_days = prior_sessions(day, HISTORY_SESSIONS)
    out: dict[str, dict[date, list[MinuteBar]]] = {s: {} for s in WATCHLIST}
    prices = {"SPY": 100.0, "AAA": 50.0, "BBB": 80.0}
    for d in hist_days:
        for sym in WATCHLIST:
            bars = session_minutes(d, price=prices[sym], volume=hist_volume, drift_per_minute=drift,
                                   or_volume=150_000.0)
            if mutate:
                bars = mutate(sym, d, bars)
            out[sym][d] = bars
            if bars:
                prices[sym] = bars[-1].close
    for sym in WATCHLIST:
        gap = today_gap.get(sym, 0.0)
        px = prices[sym] * (1.0 + gap)
        today = session_minutes(day, price=px, volume=10_000.0, drift_per_minute=drift,
                                or_volume=today_or[sym])
        if mutate:
            today = mutate(sym, day, today)
        out[sym][day] = today
    return out


def fixture_complete_flat() -> Fixture:
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005})
    return Fixture("complete_flat", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="Constant prices: 15-minute close times volume equals the one-minute sum.")


def fixture_complete_drift() -> Fixture:
    days = _history_and_today(day=FIXTURE_DAY, drift=0.01,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005})
    return Fixture("complete_drift", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="Prices move inside each 15-minute window, so dollar volume can diverge.")


def fixture_missing_open() -> Fixture:
    def mutate(sym, d, bars):
        if d == FIXTURE_DAY and sym == "AAA":
            return [b for b in bars if b.ts != at(d, REGULAR_OPEN)]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 300_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.01}, mutate=mutate)
    return Fixture("missing_opening_bar", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="AAA has no 09:30 bar today.")


def fixture_missing_last_or_bar() -> Fixture:
    def mutate(sym, d, bars):
        if d == FIXTURE_DAY and sym == "AAA":
            return [b for b in bars if b.ts != at(d, time(9, 44))]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("missing_last_or_bar", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="AAA is missing the 09:44 bar; 14 opening-range minutes remain.")


def fixture_late_arrival() -> Fixture:
    fx = fixture_missing_last_or_bar()
    return replace(fx, name="late_arrival",
                   notes="Same missing 09:44 bar as a late arrival; live data_wait is 0 in the harness.")


def fixture_sparse_today() -> Fixture:
    def mutate(sym, d, bars):
        if d == FIXTURE_DAY and sym == "AAA":
            keep = {at(d, time(9, 30)) + timedelta(minutes=i) for i in (0, 1, 2, 3, 4)}
            return [b for b in bars if b.ts in keep or b.ts >= at(d, time(9, 45))]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 300_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.01}, mutate=mutate)
    return Fixture("sparse_today_or", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="AAA has only five opening-range minutes; opening_range requires seven.")


def fixture_sparse_history() -> Fixture:
    target = prior_sessions(FIXTURE_DAY, 5)[0]

    def mutate(sym, d, bars):
        if d == target and sym == "AAA":
            keep = {at(d, REGULAR_OPEN) + timedelta(minutes=i) for i in range(4)}
            rest = [b for b in bars if b.ts >= at(d, time(9, 45))]
            return [b for b in bars if b.ts in keep] + rest
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("sparse_history_or", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes=f"AAA history on {target} has a 09:30 bar but only four opening-range minutes.")


def fixture_late_open_history() -> Fixture:
    target = prior_sessions(FIXTURE_DAY, 5)[0]

    def mutate(sym, d, bars):
        if d == target and sym == "AAA":
            return [b for b in bars if b.ts != at(d, REGULAR_OPEN)]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("late_open_history", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes=f"AAA history on {target} starts at 09:31. Aggregated 15-minute bar is still stamped 09:30.")


def fixture_missing_or_window_history() -> Fixture:
    target = prior_sessions(FIXTURE_DAY, 5)[0]

    def mutate(sym, d, bars):
        if d == target and sym == "AAA":
            return [b for b in bars if b.ts >= at(d, time(9, 45))]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("missing_or_window_history", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes=f"AAA history on {target} has no 09:30-09:44 bars; later bars remain.")


def fixture_dollar_volume_edge() -> Fixture:
    # Drift makes live 15-minute dollar volume slightly higher than the one-minute sum.
    # Scale history volume so the two paths sit on opposite sides of the $20M floor.
    days = _history_and_today(day=FIXTURE_DAY, drift=0.01, hist_volume=107.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005})
    return Fixture("dollar_volume_edge", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="History volume scaled so dollar-volume aggregation can cross min_dollar_volume.")


def fixture_missing_history_session() -> Fixture:
    missing = prior_sessions(FIXTURE_DAY, 10)[0]

    def mutate(sym, d, bars):
        if d == missing and sym == "AAA":
            return []
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("missing_history_session", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   scan=ScanConfig(min_history=20),
                   notes=f"AAA has no bars on {missing}; min_history=20 probes lookback reach.")


def fixture_untradable() -> Fixture:
    fx = fixture_complete_flat()
    assets = _default_assets(WATCHLIST)
    assets["AAA"] = {"tradable": False, "fractionable": True}
    return replace(fx, name="untradable_top", assets=assets,
                   notes="AAA ranks first but is not tradable at the fixture broker.")


def fixture_nonfractionable() -> Fixture:
    fx = fixture_complete_flat()
    assets = _default_assets(WATCHLIST)
    assets["AAA"] = {"tradable": True, "fractionable": False}
    return replace(fx, name="nonfractionable_top", assets=assets,
                   notes="AAA ranks first but is not fractionable at the fixture broker.")


def fixture_denied() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="denied_data", denied=True, data_status=DENIED,
                   notes="The fixture data client refuses bars (denied/unavailable, not a failed filter).")


def fixture_unavailable_history() -> Fixture:
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005})
    for sym in WATCHLIST:
        for d in list(days[sym]):
            if d != FIXTURE_DAY:
                days[sym][d] = []
    return Fixture("unavailable_history", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   data_status=UNAVAILABLE,
                   notes="Today's opening range is present; prior-session bars are missing.")


def fixture_half_day() -> Fixture:
    days = _history_and_today(day=HALF_DAY, drift=0.01,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005})
    return Fixture("half_day", HALF_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="Scan on the 2026-12-24 13:00 early close; history includes prior half-days.")


def fixture_tie_break() -> Fixture:
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 450_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.01})
    return Fixture("rank_tie_break", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="AAA and BBB share the same relative volume; rank ties break by symbol.")


def fixture_fallback_quiet() -> Fixture:
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 150_000.0, "AAA": 150_000.0, "BBB": 150_000.0},
                              today_gap={"AAA": -0.01, "BBB": -0.02})
    return Fixture("fallback_quiet", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   fallback=True,
                   notes="No strict qualifier; fallback is on. Gaps are negative and rel volume is 1.0.")


def fixture_no_pick_strict() -> Fixture:
    fx = fixture_fallback_quiet()
    return replace(fx, name="no_pick_strict", fallback=False,
                   notes="Same quiet tape as fallback_quiet, fallback off.")


def fixture_stale_signal() -> Fixture:
    fx = fixture_complete_flat()
    days = {s: {d: list(bars) for d, bars in fx.days[s].items()} for s in fx.days}
    # AAA breaks out on the 09:45 bar.
    day_bars = days["AAA"][FIXTURE_DAY]
    new = []
    for b in day_bars:
        if b.ts == at(FIXTURE_DAY, time(9, 45)):
            new.append(MinuteBar(b.ts, 51.0, 51.2, 50.9, 51.1, b.volume))
        elif b.ts == at(FIXTURE_DAY, time(9, 46)):
            new.append(MinuteBar(b.ts, 51.1, 51.2, 51.0, 51.15, b.volume))
        else:
            new.append(b)
    days["AAA"][FIXTURE_DAY] = new
    return Fixture("stale_signal", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes="Scan can pick AAA; a later monitor sees a 09:45 signal at 09:47.")


def fixture_missing_last_session_bar() -> Fixture:
    prev = prior_sessions(FIXTURE_DAY, 1)[0]

    def mutate(sym, d, bars):
        if d == prev:
            return [b for b in bars if b.ts != at(d, time(15, 59))]
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.01,
                              today_or={"SPY": 150_000.0, "AAA": 450_000.0, "BBB": 180_000.0},
                              today_gap={"AAA": 0.01, "BBB": 0.005}, mutate=mutate)
    return Fixture("missing_last_session_bar", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   notes=f"Prior session {prev} is missing the 15:59 bar.")


FIXTURES: dict[str, Callable[[], Fixture]] = {
    "complete_flat": fixture_complete_flat,
    "complete_drift": fixture_complete_drift,
    "missing_opening_bar": fixture_missing_open,
    "missing_last_or_bar": fixture_missing_last_or_bar,
    "late_arrival": fixture_late_arrival,
    "sparse_today_or": fixture_sparse_today,
    "sparse_history_or": fixture_sparse_history,
    "late_open_history": fixture_late_open_history,
    "missing_or_window_history": fixture_missing_or_window_history,
    "missing_history_session": fixture_missing_history_session,
    "dollar_volume_edge": fixture_dollar_volume_edge,
    "untradable_top": fixture_untradable,
    "nonfractionable_top": fixture_nonfractionable,
    "denied_data": fixture_denied,
    "unavailable_history": fixture_unavailable_history,
    "half_day": fixture_half_day,
    "rank_tie_break": fixture_tie_break,
    "fallback_quiet": fixture_fallback_quiet,
    "no_pick_strict": fixture_no_pick_strict,
    "stale_signal": fixture_stale_signal,
    "missing_last_session_bar": fixture_missing_last_session_bar,
}


# --------------------------------------------------------------------------- live fakes (offline)

class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class FixtureData:
    """Serves 1-minute bars for the scan day and 15-minute history aggregated from the same minutes."""

    def __init__(self, fixture: Fixture, clock: Clock):
        self.fixture, self.clock = fixture, clock
        self.minute = {s: list(fixture.days.get(s, {}).get(fixture.day, [])) for s in fixture.watchlist}
        self.hist15: dict[str, list[MinuteBar]] = {}
        for s in fixture.watchlist:
            bars = []
            for d, day_bars in sorted(fixture.days.get(s, {}).items()):
                if d < fixture.day and day_bars:
                    bars.extend(aggregate_15min(day_bars))
            self.hist15[s] = bars

    def get_bars(self, symbols, timeframe, start, end):
        if self.fixture.denied:
            raise live.AlpacaError("market data request failed: HTTP 403")
        now = self.clock()
        src = self.minute if timeframe == "1Min" else self.hist15
        width = timedelta(minutes=1 if timeframe == "1Min" else 15)
        return {s: [b for b in src.get(s, []) if start <= b.ts < end and b.ts + width <= now]
                for s in symbols}


class FixtureBroker:
    def __init__(self, assets: dict[str, dict], day: date):
        self.assets = assets
        self.day = day
        self.account = {"account_number": ACCOUNT, "cash": "500", "non_marginable_buying_power": "500",
                        "trading_blocked": False, "account_blocked": False}

    def get_account(self):
        return dict(self.account)

    def get_asset(self, symbol):
        return self.assets.get(symbol)

    def get_calendar(self, start, end):
        d = date.fromisoformat(start)
        if not is_session(d):
            return []
        return [{"date": start, "open": "09:30", "close": session_close(d).strftime("%H:%M")}]

    def get_position(self, symbol):
        return None

    def get_positions(self):
        return []

    def get_order_by_client_id(self, cid):
        return None

    def list_open_orders(self):
        return []

    def submit_order(self, order):
        raise AssertionError("parity harness must not place orders")

    def cancel_order(self, oid):
        raise AssertionError("parity harness must not cancel orders")


# --------------------------------------------------------------------------- feature observation

def _filter_reason(last_price: float, or_vols: list[float], dollar_vols: list[float],
                   prev_close: float | None, rng_volume: float, first_open: float,
                   scan: ScanConfig) -> tuple[str, dict[str, float | None]]:
    features = {
        "or_history_n": float(len(or_vols)),
        "dollar_history_n": float(len(dollar_vols)),
        "prev_close": prev_close,
        "or_volume": rng_volume,
        "avg_or_volume": (sum(or_vols) / len(or_vols)) if or_vols else None,
        "rel_volume": None,
        "gap": None,
        "dollar_volume": (sum(dollar_vols) / len(dollar_vols)) if dollar_vols else None,
        "last_price": last_price,
    }
    if len(or_vols) < scan.min_history or prev_close is None or not dollar_vols:
        return INSUFFICIENT_HISTORY, features
    avg_or = features["avg_or_volume"] or 0.0
    rel = rng_volume / avg_or if avg_or > 0 else 0.0
    gap = first_open / prev_close - 1.0
    dv = features["dollar_volume"] or 0.0
    features["rel_volume"] = rel
    features["gap"] = gap
    if last_price < scan.min_price:
        return FAILED_PRICE, features
    if dv < scan.min_dollar_volume:
        return FAILED_DOLLAR, features
    if rel < scan.min_rel_volume:
        return FAILED_REL, features
    if gap < scan.min_gap:
        return FAILED_GAP, features
    return QUALIFIED, features


def observe_backtest(fixture: Fixture) -> dict[str, Any]:
    universe = {}
    for sym in fixture.watchlist:
        days = {d: bars for d, bars in fixture.days.get(sym, {}).items() if bars}
        if days:
            universe[sym] = to_symbol_data(sym, days)
    symbols = {}
    end = fixture.rule.or_end(fixture.day)
    for sym in fixture.watchlist:
        data = universe.get(sym)
        bars = (data.days.get(fixture.day) if data else None) or []
        visible = [b for b in bars if b.ts < end]
        rng = opening_range(visible, fixture.day, fixture.rule) if visible else None
        if fixture.denied:
            symbols[sym] = {"reason": DENIED, "features": {}, "rank": None}
            continue
        if fixture.data_status in (DENIED, UNAVAILABLE) and not bars:
            symbols[sym] = {"reason": fixture.data_status, "features": {}, "rank": None}
            continue
        if rng is None:
            reason = UNAVAILABLE if not visible else INCOMPLETE_OR
            if fixture.data_status == DENIED:
                reason = DENIED
            symbols[sym] = {"reason": reason, "features": {"or_bars": len(visible)}, "rank": None}
            continue
        or_vols, dollar_vols, prev_close = _history(data, fixture.day, fixture.scan.lookback, fixture.rule)
        reason, feats = _filter_reason(visible[-1].close, or_vols, dollar_vols, prev_close,
                                       rng.volume, rng.first_open, fixture.scan)
        feats["or_bars"] = rng.bars
        feats["or_high"] = rng.high
        feats["or_low"] = rng.low
        symbols[sym] = {"reason": reason, "features": feats, "rank": None,
                        "or_vols": or_vols, "dollar_vols": dollar_vols}
    if fixture.denied:
        ranked = []
        pick, kind = None, None
    else:
        ranked = candidates(universe, fixture.day, fixture.rule, fixture.scan) if universe else []
        pick, kind = pick_with_fallback(universe, fixture.day, fixture.rule, fixture.scan, fixture.fallback)
    for i, c in enumerate(ranked, start=1):
        symbols[c.symbol]["rank"] = i
        symbols[c.symbol]["candidate"] = {"rel_volume": c.rel_volume, "gap": c.gap,
                                          "price": c.price, "dollar_volume": c.dollar_volume}
    fallback_ranked = []
    if fixture.fallback and (pick is None or kind == PICK_FALLBACK):
        fallback_ranked = candidates(universe, fixture.day, fixture.rule, fallback_scan(fixture.scan))
    return {
        "path": "backtest",
        "symbols": symbols,
        "ranked": [c.symbol for c in ranked],
        "fallback_ranked": [c.symbol for c in fallback_ranked],
        "pick": pick.symbol if pick else None,
        "pick_type": kind,
        "eligibility": "historical files have no tradable/fractionable flag; membership is the watchlist as given",
    }


def observe_live(fixture: Fixture) -> dict[str, Any]:
    clock = Clock(utc(fixture.day, 9, 45, 2))
    data = FixtureData(fixture, clock)
    broker = FixtureBroker(fixture.assets or _default_assets(fixture.watchlist), fixture.day)
    store = live.MemoryStore()
    cfg = live.WorkerConfig(watchlist=fixture.watchlist, expected_account=ACCOUNT,
                            fallback_pick=fixture.fallback, data_wait=timedelta(0),
                            rule=fixture.rule, scan=fixture.scan)
    deps = live.Deps(broker=broker, data=data, store=store, kill_switch=lambda: None,
                     notify=lambda *a, **k: None, metric=lambda *a, **k: None,
                     clock=clock, sleep=clock.sleep, config=cfg)
    captured: list[tuple] = []
    orig = live.evaluate_candidate

    def wrapped(symbol, rng, last, or_vols, dollar, prev_close, scan):
        captured.append((symbol, rng, last, list(or_vols), list(dollar), prev_close, scan))
        return orig(symbol, rng, last, or_vols, dollar, prev_close, scan)

    live.evaluate_candidate = wrapped
    try:
        event = {"workflow": live.WORKFLOW, "mode": "scan",
                 "scheduled_at": utc(fixture.day, 9, 45).isoformat().replace("+00:00", "Z")}
        result = live.handle(event, deps)
    finally:
        live.evaluate_candidate = orig

    state = store.states.get(fixture.day) or {}
    skipped = dict(state.get("skipped") or {})
    symbols: dict[str, Any] = {}
    # Reconstruct live inputs the same way do_scan does, without changing do_scan.
    today_end = fixture.rule.or_end(fixture.day)
    first = fixture.day
    prior: list[date] = []
    while len(prior) < fixture.scan.lookback:
        first -= timedelta(days=1)
        if is_session(first):
            prior.append(first)
    if fixture.denied or result.get("status") == "error":
        today = {s: [] for s in fixture.watchlist}
        hist = {s: [] for s in fixture.watchlist}
    else:
        today = data.get_bars(list(fixture.watchlist), "1Min", at(fixture.day, REGULAR_OPEN), today_end)
        hist = data.get_bars(list(fixture.watchlist), "15Min", at(prior[-1], REGULAR_OPEN),
                             at(fixture.day, REGULAR_OPEN))
    for sym in fixture.watchlist:
        today_bars = today.get(sym, [])
        rng = opening_range(today_bars, fixture.day, fixture.rule)
        if fixture.denied or result.get("status") == "error":
            symbols[sym] = {"reason": DENIED if fixture.denied else UNAVAILABLE,
                            "features": {}, "rank": None, "live_skipped": skipped.get(sym)}
            continue
        if rng is None:
            reason = UNAVAILABLE if not today_bars else INCOMPLETE_OR
            symbols[sym] = {"reason": reason, "features": {"or_bars": len(today_bars)},
                            "rank": None, "live_skipped": skipped.get(sym)}
            continue
        by_day: dict[date, list[MinuteBar]] = {}
        for b in hist.get(sym, []):
            if REGULAR_OPEN <= b.ts.time() < session_close(b.ts.date()):
                by_day.setdefault(b.ts.date(), []).append(b)
        days = sorted(d for d in by_day if d in prior)
        or_vols = [sum(b.volume for b in by_day[d] if b.ts < fixture.rule.or_end(d)) for d in days
                   if by_day[d][0].ts == at(d, REGULAR_OPEN)]
        dollar = [sum(b.close * b.volume for b in by_day[d]) for d in days]
        prev_close = by_day[days[-1]][-1].close if days else None
        last = today_bars[-1].close
        reason, feats = _filter_reason(last, or_vols, dollar, prev_close, rng.volume, rng.first_open,
                                       fixture.scan)
        feats["or_bars"] = rng.bars
        feats["or_high"] = rng.high
        feats["or_low"] = rng.low
        feats["history_days"] = [d.isoformat() for d in days]
        asset = fixture.assets.get(sym) or {}
        if reason == QUALIFIED and not (asset.get("tradable") and asset.get("fractionable")):
            # Eligibility is applied after ranking in live.do_scan; record it here for the journal.
            feats["asset_tradable"] = bool(asset.get("tradable"))
            feats["asset_fractionable"] = bool(asset.get("fractionable"))
        symbols[sym] = {"reason": reason, "features": feats, "rank": None,
                        "live_skipped": skipped.get(sym), "or_vols": or_vols, "dollar_vols": dollar}

    ranked_syms = [c["symbol"] for c in (state.get("candidates") or [])]
    for i, sym in enumerate(ranked_syms, start=1):
        if sym in symbols:
            symbols[sym]["rank"] = i
    pick = state.get("symbol") if state.get("phase") == "watching" else None
    pick_type = state.get("pick_type") if pick else None
    for sym, info in symbols.items():
        skipped_reason = skipped.get(sym)
        if skipped_reason and "not tradable" in skipped_reason:
            info["reason"] = INELIGIBLE
        elif skipped_reason == "incomplete opening range" and info.get("reason") not in (DENIED, UNAVAILABLE):
            info["reason"] = INCOMPLETE_OR
    return {
        "path": "live",
        "result": result,
        "state_outcome": state.get("outcome") or state.get("phase"),
        "symbols": symbols,
        "ranked": ranked_syms,
        "fallback_ranked": [c["symbol"] for c in (state.get("fallback_candidates") or [])],
        "pick": pick,
        "pick_type": pick_type,
        "skipped": skipped,
        "captured_evaluate_calls": len(captured),
        "eligibility": "live reads broker get_asset tradable and fractionable at scan time",
        "orders_submitted": 0,
    }


def _num_delta(a, b) -> dict[str, Any] | None:
    if a is None and b is None:
        return None
    if a is None or b is None:
        return {"live": a, "backtest": b, "abs": None, "rel": None, "match": False}
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return {"live": a, "backtest": b, "match": a == b}
    abs_d = abs(fa - fb)
    rel = abs_d / max(abs(fb), 1e-12)
    return {"live": fa, "backtest": fb, "abs": abs_d, "rel": rel, "match": abs_d <= 1e-9}


FEATURE_KEYS = ("or_volume", "rel_volume", "gap", "dollar_volume", "prev_close", "last_price",
                "or_history_n", "dollar_history_n", "or_bars")


def compare_paths(live_obs: dict, bt_obs: dict, fixture: Fixture) -> dict[str, Any]:
    disagreements = []
    feature_rows = []
    symbols = sorted(set(live_obs["symbols"]) | set(bt_obs["symbols"]))
    for sym in symbols:
        lv = live_obs["symbols"].get(sym) or {}
        bt = bt_obs["symbols"].get(sym) or {}
        if lv.get("reason") != bt.get("reason"):
            disagreements.append({"kind": "reason", "symbol": sym,
                                  "live": lv.get("reason"), "backtest": bt.get("reason")})
        if lv.get("rank") != bt.get("rank"):
            disagreements.append({"kind": "rank", "symbol": sym,
                                  "live": lv.get("rank"), "backtest": bt.get("rank")})
        lf, bf = lv.get("features") or {}, bt.get("features") or {}
        for key in FEATURE_KEYS:
            delta = _num_delta(lf.get(key), bf.get(key))
            if delta is None:
                continue
            feature_rows.append({"symbol": sym, "feature": key, **delta})
            if not delta.get("match"):
                disagreements.append({"kind": "feature", "symbol": sym, "feature": key, **delta})
    if live_obs.get("pick") != bt_obs.get("pick") or live_obs.get("pick_type") != bt_obs.get("pick_type"):
        disagreements.append({"kind": "decision", "live_pick": live_obs.get("pick"),
                              "backtest_pick": bt_obs.get("pick"),
                              "live_pick_type": live_obs.get("pick_type"),
                              "backtest_pick_type": bt_obs.get("pick_type")})
    if live_obs.get("ranked") != bt_obs.get("ranked"):
        disagreements.append({"kind": "ranked_list", "live": live_obs.get("ranked"),
                              "backtest": bt_obs.get("ranked")})
    return {
        "feature_rows": feature_rows,
        "disagreements": disagreements,
        "decision_match": live_obs.get("pick") == bt_obs.get("pick")
        and live_obs.get("pick_type") == bt_obs.get("pick_type"),
        "n_feature_mismatch": sum(1 for r in feature_rows if not r.get("match")),
        "n_disagreements": len(disagreements),
    }


def journal_record(fixture: Fixture, live_obs: dict, bt_obs: dict, comparison: dict,
                   head: str) -> dict[str, Any]:
    """Read-only #15-aligned reconciliation record. Not written by the worker."""
    as_of = utc(fixture.day, 9, 45).isoformat().replace("+00:00", "Z")
    symbols = []
    for sym in fixture.watchlist:
        lv = live_obs["symbols"].get(sym) or {}
        bt = bt_obs["symbols"].get(sym) or {}
        lf, bf = lv.get("features") or {}, bt.get("features") or {}
        symbols.append({
            "symbol": sym,
            "expected": {k: bf.get(k) for k in FEATURE_KEYS},
            "observed": {k: lf.get(k) for k in FEATURE_KEYS},
            "backtest_reason": bt.get("reason"),
            "live_reason": lv.get("reason"),
            "live_skipped": lv.get("live_skipped"),
            "rank_expected": bt.get("rank"),
            "rank_observed": lv.get("rank"),
        })
    skipped_reason = None
    if live_obs.get("pick") is None:
        skipped_reason = NO_PICK if live_obs.get("result", {}).get("status") != "error" else (
            DENIED if fixture.denied else UNAVAILABLE)
    return {
        "record_type": "scan_parity_reconciliation",
        "issue": 45,
        "session": fixture.day.isoformat(),
        "as_of": as_of,
        "commit": head,
        "baseline_commit": BASELINE_COMMIT,
        "config_id": config_id(fixture.rule, fixture.scan, fixture.watchlist, fixture.fallback),
        "source_feed": SOURCE_FEED,
        "data_status": fixture.data_status,
        "fixture": fixture.name,
        "thresholds": asdict(fixture.scan),
        "fallback": fixture.fallback,
        "pick_expected": bt_obs.get("pick"),
        "pick_observed": live_obs.get("pick"),
        "pick_type_expected": bt_obs.get("pick_type"),
        "pick_type_observed": live_obs.get("pick_type"),
        "skipped_reason": skipped_reason,
        "symbols": symbols,
        "parity": {
            "decision_match": comparison["decision_match"],
            "n_disagreements": comparison["n_disagreements"],
            "n_feature_mismatch": comparison["n_feature_mismatch"],
        },
        "eligibility_limitation": {
            "live": live_obs.get("eligibility"),
            "backtest": bt_obs.get("eligibility"),
        },
    }


def probe_stale_signal(fixture: Fixture, live_obs: dict) -> dict[str, Any]:
    """Scan vs fill-path: a stale signal is not a failed scan filter. Fill model stays in #28."""
    pick = live_obs.get("pick")
    if not pick:
        return {"status": "no_pick", "class": None}
    universe = {s: to_symbol_data(s, {d: b for d, b in fixture.days[s].items() if b})
                for s in fixture.watchlist}
    bars = universe[pick].days[fixture.day]
    sig = find_entry(pick, bars, fixture.day, fixture.rule)
    clock = Clock(utc(fixture.day, 9, 47, 2))
    data = FixtureData(fixture, clock)
    broker = FixtureBroker(fixture.assets, fixture.day)
    store = live.MemoryStore()
    # Re-run scan at 09:45, then monitor at 09:47 so the 09:45 signal is older than the latest bar.
    scan_clock = Clock(utc(fixture.day, 9, 45, 2))
    scan_data = FixtureData(fixture, scan_clock)
    cfg = live.WorkerConfig(watchlist=fixture.watchlist, expected_account=ACCOUNT,
                            fallback_pick=fixture.fallback, data_wait=timedelta(0),
                            rule=fixture.rule, scan=fixture.scan)
    deps = live.Deps(broker=broker, data=scan_data, store=store, kill_switch=lambda: None,
                     notify=lambda *a, **k: None, metric=lambda *a, **k: None,
                     clock=scan_clock, sleep=scan_clock.sleep, config=cfg)
    live.handle({"workflow": live.WORKFLOW, "mode": "scan",
                 "scheduled_at": utc(fixture.day, 9, 45).isoformat().replace("+00:00", "Z")}, deps)
    deps = live.Deps(broker=broker, data=data, store=store, kill_switch=lambda: None,
                     notify=lambda *a, **k: None, metric=lambda *a, **k: None,
                     clock=clock, sleep=clock.sleep, config=cfg)
    mon = live.handle({"workflow": live.WORKFLOW, "mode": "monitor",
                       "scheduled_at": utc(fixture.day, 9, 47).isoformat().replace("+00:00", "Z")}, deps)
    live_class = STALE_SIGNAL if mon.get("status") == "missed_entry" else mon.get("status")
    return {
        "scan_pick": pick,
        "scan_reason": QUALIFIED,
        "backtest_signal": None if sig is None else sig.signal_ts.isoformat(),
        "live_monitor": mon,
        "class": live_class,
        "note": "stale_signal is a fill-path outcome (#28), distinct from a failed scan filter",
    }


def run_fixture(fixture: Fixture, head: str | None = None) -> dict[str, Any]:
    head = head or git_head()
    live_obs = observe_live(fixture)
    bt_obs = observe_backtest(fixture)
    comparison = compare_paths(live_obs, bt_obs, fixture)
    record = journal_record(fixture, live_obs, bt_obs, comparison, head)
    out = {
        "fixture": fixture.name,
        "notes": fixture.notes,
        "day": fixture.day.isoformat(),
        "live": {k: live_obs[k] for k in ("pick", "pick_type", "ranked", "skipped", "result",
                                          "eligibility", "state_outcome") if k in live_obs},
        "backtest": {k: bt_obs[k] for k in ("pick", "pick_type", "ranked", "eligibility")},
        "comparison": comparison,
        "journal": record,
        "live_symbols": live_obs["symbols"],
        "backtest_symbols": bt_obs["symbols"],
    }
    if fixture.name == "stale_signal":
        out["stale_signal"] = probe_stale_signal(fixture, live_obs)
    return out


def run_all(names: list[str] | None = None) -> dict[str, Any]:
    head = git_head()
    names = names or list(FIXTURES)
    rows = [run_fixture(FIXTURES[n](), head) for n in names]
    # Determinism: a second pass of the first fixture must match.
    again = run_fixture(FIXTURES[names[0]](), head)
    deterministic = json.dumps(rows[0]["journal"], sort_keys=True, default=str) == json.dumps(
        again["journal"], sort_keys=True, default=str)
    decision_matches = sum(1 for r in rows if r["comparison"]["decision_match"])
    return {
        "baseline": baseline_inputs(),
        "head": head,
        "fixtures": rows,
        "summary": {
            "n_fixtures": len(rows),
            "decision_matches": decision_matches,
            "decision_mismatches": len(rows) - decision_matches,
            "deterministic": deterministic,
            "historical_paper_evidence": {
                "status": "unavailable",
                "needed": [
                    "matched SIP and IEX one-minute bars for the live watchlist (data/minute or data/feedcheck-*)",
                    "read-only live scan STATE/audit records for those sessions",
                    "point-in-time tradable/fractionable flags (today's flags are not historical membership)",
                    "proposed #15 journal writes (design only; worker does not write them)",
                ],
            },
        },
    }


def render(report: dict[str, Any]) -> str:
    b = report["baseline"]
    lines = [
        f"baseline commit: {b['baseline_commit']}",
        f"harness head: {report['head']}",
        f"config_id strict/fallback: {b['config_id_strict']} / {b['config_id_fallback']}",
        f"scan defaults: lookback={b['scan']['lookback']} min_history={b['scan']['min_history']} "
        f"min_rel_volume={b['scan']['min_rel_volume']} min_gap={b['scan']['min_gap']} "
        f"min_price={b['scan']['min_price']} min_dollar_volume={b['scan']['min_dollar_volume']}",
        f"fixtures: {report['summary']['n_fixtures']}; decision matches: "
        f"{report['summary']['decision_matches']}; mismatches: {report['summary']['decision_mismatches']}; "
        f"deterministic: {report['summary']['deterministic']}",
        "historical/paper evidence: unavailable (see research note)",
        "",
    ]
    for row in report["fixtures"]:
        c = row["comparison"]
        flag = "MATCH" if c["decision_match"] else "DISAGREE"
        lines.append(f"{row['fixture']}: {flag} live={row['live'].get('pick')}/{row['live'].get('pick_type')} "
                     f"backtest={row['backtest'].get('pick')}/{row['backtest'].get('pick_type')} "
                     f"feature_mismatches={c['n_feature_mismatch']} disagreements={c['n_disagreements']}")
        for d in c["disagreements"]:
            if d["kind"] == "feature" and d.get("feature") in ("dollar_volume", "rel_volume", "gap",
                                                                "or_history_n", "prev_close"):
                lines.append(f"  {d['symbol']} {d['feature']}: live={d.get('live')} backtest={d.get('backtest')}")
            elif d["kind"] != "feature":
                lines.append(f"  {d}")
        if row.get("stale_signal"):
            lines.append(f"  stale_signal class={row['stale_signal'].get('class')} "
                         f"monitor={row['stale_signal'].get('live_monitor')}")
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--json", action="store_true")
    p.add_argument("--fixture", action="append", default=[], help="run only these fixture names")
    args = p.parse_args(argv)
    names = args.fixture or None
    if names:
        unknown = [n for n in names if n not in FIXTURES]
        if unknown:
            raise SystemExit(f"unknown fixture(s): {', '.join(unknown)}")
    report = run_all(names)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
