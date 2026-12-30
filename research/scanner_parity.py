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
UNKNOWN = "unknown"
ERROR = "error"
PASS_STRICT = "strict"
PASS_FALLBACK = "fallback"
COMPARABLE_DECISIONS = frozenset({PICK_STRICT, PICK_FALLBACK, NO_PICK})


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
    feed_error: bool = False
    data_status: str = "ok"
    notes: str = ""
    data_wait: timedelta = timedelta(0)
    late_last_bar_after: timedelta | None = None
    never_last_bar: bool = False
    live_hide_today: bool = False
    backtest_hide_today: bool = False
    backtest_hide_history: bool = False
    backtest_denied: bool = False
    alter_feed_after_scan: bool = False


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
    fx = fixture_complete_flat()
    return replace(fx, name="late_arrival", data_wait=timedelta(seconds=4),
                   late_last_bar_after=timedelta(seconds=2),
                   notes="09:44 is absent on the first live fetch and arrives after one 2s retry, before data_wait.")


def fixture_late_arrival_timeout() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="late_arrival_timeout", data_wait=timedelta(seconds=4),
                   never_last_bar=True,
                   notes="Live never receives the 09:44 bar; data_wait expires. Backtest file still has 09:44.")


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
    return replace(fx, name="denied_data", denied=True, backtest_denied=True, data_status=DENIED,
                   notes="Both paths treat the feed as denied. This is not a comparable no-pick.")


def fixture_denied_live_only() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="denied_live_only", denied=True, data_status=DENIED,
                   notes="Live feed is denied; the backtest still reads the fixture files.")


def fixture_scan_error() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="scan_error", feed_error=True, data_status=ERROR,
                   notes="Live data client raises a non-denied error; the scan cannot evaluate.")


def fixture_live_no_data() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="live_no_data", live_hide_today=True, data_status=UNAVAILABLE,
                   notes="Live receives no opening-range bars; the backtest still has the fixture minutes.")


def fixture_backtest_no_data() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="backtest_no_data", backtest_hide_today=True, data_status=UNAVAILABLE,
                   notes="Backtest fixture minutes for today are withheld; live still receives the opening range.")


def fixture_feed_changes_after_scan() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="feed_changes_after_scan", alter_feed_after_scan=True,
                   notes="A post-scan refetch would see different volumes; observed features must stay the evaluated ones.")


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


def fixture_strict_with_fallback() -> Fixture:
    fx = fixture_complete_flat()
    return replace(fx, name="strict_with_fallback", fallback=True,
                   notes="Fallback is enabled, but a strict pick exists, so the worker never runs the fallback pass.")


def fixture_eligibility_then_fallback() -> Fixture:
    fx = fixture_complete_flat()
    assets = _default_assets(WATCHLIST)
    assets["AAA"] = {"tradable": False, "fractionable": True}
    return replace(fx, name="eligibility_then_fallback", fallback=True, assets=assets,
                   notes="AAA is the strict rank leader but untradable, so live runs fallback. The backtest has no eligibility check and keeps the strict pick.")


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


def fixture_fallback_order_split() -> Fixture:
    """Same fallback top pick, different later fallback order if history completeness diverges.

    Sparse BBB history changes live relative volume versus the backtest. The fixture is
    built so AAA stays first on both paths while BBB and SPY can swap behind it.
    """
    target = prior_sessions(FIXTURE_DAY, 5)[0]

    def mutate(sym, d, bars):
        if d == target and sym == "BBB":
            keep = {at(d, REGULAR_OPEN) + timedelta(minutes=i) for i in range(4)}
            rest = [b for b in bars if b.ts >= at(d, time(9, 45))]
            return [b for b in bars if b.ts in keep] + rest
        return bars
    days = _history_and_today(day=FIXTURE_DAY, drift=0.0,
                              today_or={"SPY": 198_000.0, "AAA": 450_000.0, "BBB": 195_000.0},
                              today_gap={"SPY": -0.01, "AAA": -0.01, "BBB": -0.01}, mutate=mutate)
    return Fixture("fallback_order_split", FIXTURE_DAY, days, assets=_default_assets(WATCHLIST),
                   fallback=True,
                   notes="Fallback is on. AAA is the shared top fallback name; BBB/SPY order can diverge.")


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
    "late_arrival_timeout": fixture_late_arrival_timeout,
    "sparse_today_or": fixture_sparse_today,
    "sparse_history_or": fixture_sparse_history,
    "late_open_history": fixture_late_open_history,
    "missing_or_window_history": fixture_missing_or_window_history,
    "missing_history_session": fixture_missing_history_session,
    "dollar_volume_edge": fixture_dollar_volume_edge,
    "untradable_top": fixture_untradable,
    "nonfractionable_top": fixture_nonfractionable,
    "denied_data": fixture_denied,
    "denied_live_only": fixture_denied_live_only,
    "scan_error": fixture_scan_error,
    "live_no_data": fixture_live_no_data,
    "backtest_no_data": fixture_backtest_no_data,
    "feed_changes_after_scan": fixture_feed_changes_after_scan,
    "unavailable_history": fixture_unavailable_history,
    "half_day": fixture_half_day,
    "rank_tie_break": fixture_tie_break,
    "strict_with_fallback": fixture_strict_with_fallback,
    "eligibility_then_fallback": fixture_eligibility_then_fallback,
    "fallback_quiet": fixture_fallback_quiet,
    "fallback_order_split": fixture_fallback_order_split,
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
        self.scan_finished = False
        self.late_release_at = None
        if fixture.late_last_bar_after is not None:
            self.late_release_at = clock() + fixture.late_last_bar_after
        for s in fixture.watchlist:
            bars = []
            for d, day_bars in sorted(fixture.days.get(s, {}).items()):
                if d < fixture.day and day_bars:
                    bars.extend(aggregate_15min(day_bars))
            self.hist15[s] = bars

    def get_bars(self, symbols, timeframe, start, end):
        if self.fixture.denied:
            raise live.AlpacaError("market data request failed: HTTP 403")
        if self.fixture.feed_error:
            raise live.AlpacaError("market data request failed: HTTP 500")
        now = self.clock()
        src = self.minute if timeframe == "1Min" else self.hist15
        width = timedelta(minutes=1 if timeframe == "1Min" else 15)
        out = {s: [b for b in src.get(s, []) if start <= b.ts < end and b.ts + width <= now]
               for s in symbols}
        if timeframe == "1Min":
            hide_last = self.fixture.never_last_bar or (
                self.late_release_at is not None and now < self.late_release_at)
            if hide_last:
                last = at(self.fixture.day, time(9, 44))
                out = {s: [b for b in bars if b.ts != last] for s, bars in out.items()}
            if self.fixture.live_hide_today:
                out = {s: [] for s in out}
        if self.scan_finished and self.fixture.alter_feed_after_scan:
            out = {s: [MinuteBar(b.ts, b.open, b.high, b.low, b.close, b.volume * 2) for b in bars]
                   for s, bars in out.items()}
        return out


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


def _unknown_features() -> dict[str, None]:
    return {k: None for k in FEATURE_KEYS}


def _features_from_eval(rng, last, or_vols, dollar, prev_close, scan) -> tuple[str, dict]:
    reason, feats = _filter_reason(last, list(or_vols), list(dollar), prev_close,
                                   rng.volume, rng.first_open, scan)
    feats["or_bars"] = rng.bars
    feats["or_high"] = rng.high
    feats["or_low"] = rng.low
    return reason, feats


def _pass_name(scan: ScanConfig) -> str:
    if scan.min_rel_volume == 0.0 and scan.min_gap == float("-inf"):
        return PASS_FALLBACK
    return PASS_STRICT


def _history_present(fixture: Fixture, *, backtest: bool) -> bool:
    if backtest and fixture.backtest_hide_history:
        return False
    for sym in fixture.watchlist:
        if any(d < fixture.day and bars for d, bars in fixture.days.get(sym, {}).items()):
            return True
    return False


def _today_present(fixture: Fixture, *, backtest: bool) -> bool:
    if backtest and fixture.backtest_hide_today:
        return False
    if not backtest and fixture.live_hide_today:
        return False
    return any(fixture.days.get(sym, {}).get(fixture.day) for sym in fixture.watchlist)


def _side_unavailable(fixture: Fixture, *, backtest: bool) -> bool:
    if backtest and fixture.backtest_denied:
        return False
    if not backtest and (fixture.denied or fixture.feed_error):
        return False
    return not _today_present(fixture, backtest=backtest) or not _history_present(fixture, backtest=backtest)


def _live_decision_class(fixture: Fixture, result: dict, state: dict) -> str:
    status = result.get("status")
    if fixture.denied or (status == "error" and "403" in str(result.get("error", ""))):
        return DENIED
    if fixture.feed_error or status == "error":
        return ERROR
    if _side_unavailable(fixture, backtest=False):
        return UNAVAILABLE
    if status == "picked":
        return state.get("pick_type") or UNKNOWN
    if status == "no_pick":
        return NO_PICK
    return UNKNOWN


def _backtest_decision_class(fixture: Fixture, pick, kind) -> str:
    if fixture.backtest_denied:
        return DENIED
    if _side_unavailable(fixture, backtest=True):
        return UNAVAILABLE
    if pick is not None and kind == PICK_STRICT:
        return PICK_STRICT
    if pick is not None and kind == PICK_FALLBACK:
        return PICK_FALLBACK
    if pick is None:
        return NO_PICK
    return UNKNOWN


def observe_backtest(fixture: Fixture) -> dict[str, Any]:
    universe = {}
    for sym in fixture.watchlist:
        days = {d: bars for d, bars in fixture.days.get(sym, {}).items() if bars}
        if fixture.backtest_hide_today:
            days.pop(fixture.day, None)
        if fixture.backtest_hide_history:
            days = {d: bars for d, bars in days.items() if d == fixture.day}
        if days:
            universe[sym] = to_symbol_data(sym, days)
    symbols = {}
    end = fixture.rule.or_end(fixture.day)
    for sym in fixture.watchlist:
        data = universe.get(sym)
        bars = (data.days.get(fixture.day) if data else None) or []
        if fixture.backtest_hide_today:
            bars = []
        visible = [b for b in bars if b.ts < end]
        rng = opening_range(visible, fixture.day, fixture.rule) if visible else None
        if fixture.backtest_denied:
            symbols[sym] = {"reason": DENIED, "features": _unknown_features(), "rank": None,
                            "fallback_reason": DENIED, "fallback_features": _unknown_features(),
                            "fallback_rank": None, "evaluated": False}
            continue
        if fixture.data_status in (DENIED, UNAVAILABLE) and not bars and not fixture.live_hide_today:
            symbols[sym] = {"reason": fixture.data_status, "features": _unknown_features(), "rank": None,
                            "fallback_reason": fixture.data_status,
                            "fallback_features": _unknown_features(), "fallback_rank": None,
                            "evaluated": False}
            continue
        if rng is None:
            reason = UNAVAILABLE if not visible else INCOMPLETE_OR
            symbols[sym] = {"reason": reason, "features": _unknown_features(), "rank": None,
                            "fallback_reason": reason, "fallback_features": _unknown_features(),
                            "fallback_rank": None, "evaluated": False}
            continue
        if fixture.backtest_hide_history and data is not None:
            data = SymbolData(data.symbol, {fixture.day: data.days.get(fixture.day, [])}, data.synthetic)
        or_vols, dollar_vols, prev_close = _history(data, fixture.day, fixture.scan.lookback, fixture.rule)
        reason, feats = _filter_reason(visible[-1].close, or_vols, dollar_vols, prev_close,
                                       rng.volume, rng.first_open, fixture.scan)
        feats["or_bars"] = rng.bars
        feats["or_high"] = rng.high
        feats["or_low"] = rng.low
        fb_reason, fb_feats = _filter_reason(visible[-1].close, or_vols, dollar_vols, prev_close,
                                             rng.volume, rng.first_open, fallback_scan(fixture.scan))
        fb_feats["or_bars"] = rng.bars
        symbols[sym] = {"reason": reason, "features": feats, "rank": None,
                        "fallback_reason": fb_reason if fixture.fallback else None,
                        "fallback_features": fb_feats if fixture.fallback else _unknown_features(),
                        "fallback_rank": None, "evaluated": True,
                        "or_vols": or_vols, "dollar_vols": dollar_vols}
    if fixture.backtest_denied:
        ranked, pick, kind = [], None, None
    else:
        ranked = candidates(universe, fixture.day, fixture.rule, fixture.scan) if universe else []
        pick, kind = pick_with_fallback(universe, fixture.day, fixture.rule, fixture.scan, fixture.fallback)
    for i, c in enumerate(ranked, start=1):
        symbols[c.symbol]["rank"] = i
        symbols[c.symbol]["candidate"] = {"rel_volume": c.rel_volume, "gap": c.gap,
                                          "price": c.price, "dollar_volume": c.dollar_volume}
    # Match pick_with_fallback: the fallback pass runs only when the strict pick is empty.
    fallback_ran = bool(fixture.fallback and not fixture.backtest_denied and not ranked)
    fallback_ranked = []
    if fallback_ran:
        fallback_ranked = candidates(universe, fixture.day, fixture.rule, fallback_scan(fixture.scan))
        for i, c in enumerate(fallback_ranked, start=1):
            if c.symbol in symbols:
                symbols[c.symbol]["fallback_rank"] = i
    elif fixture.fallback:
        for info in symbols.values():
            info["fallback_reason"] = None
            info["fallback_features"] = _unknown_features()
            info["fallback_rank"] = None
            info["evaluated_fallback"] = False
    decision = _backtest_decision_class(fixture, pick, kind)
    return {
        "path": "backtest",
        "symbols": symbols,
        "ranked": [c.symbol for c in ranked],
        "fallback_ranked": [c.symbol for c in fallback_ranked],
        "fallback_ran": fallback_ran,
        "pick": pick.symbol if pick else None,
        "pick_type": kind,
        "decision_class": decision,
        "scan_outcome": kind or (NO_PICK if pick is None else UNKNOWN),
        "eligibility": "historical files have no tradable/fractionable flag; membership is the watchlist as given",
    }


def observe_live(fixture: Fixture) -> dict[str, Any]:
    clock = Clock(utc(fixture.day, 9, 45, 2))
    data = FixtureData(fixture, clock)
    broker = FixtureBroker(fixture.assets or _default_assets(fixture.watchlist), fixture.day)
    store = live.MemoryStore()
    cfg = live.WorkerConfig(watchlist=fixture.watchlist, expected_account=ACCOUNT,
                            fallback_pick=fixture.fallback, data_wait=fixture.data_wait,
                            rule=fixture.rule, scan=fixture.scan)
    deps = live.Deps(broker=broker, data=data, store=store, kill_switch=lambda: None,
                     notify=lambda *a, **k: None, metric=lambda *a, **k: None,
                     clock=clock, sleep=clock.sleep, config=cfg)
    captured: dict[tuple[str, str], tuple] = {}
    orig = live.evaluate_candidate

    def wrapped(symbol, rng, last, or_vols, dollar, prev_close, scan):
        captured[(symbol, _pass_name(scan))] = (symbol, rng, last, list(or_vols), list(dollar),
                                                prev_close, scan)
        return orig(symbol, rng, last, or_vols, dollar, prev_close, scan)

    live.evaluate_candidate = wrapped
    try:
        event = {"workflow": live.WORKFLOW, "mode": "scan",
                 "scheduled_at": utc(fixture.day, 9, 45).isoformat().replace("+00:00", "Z")}
        result = live.handle(event, deps)
    finally:
        live.evaluate_candidate = orig
        data.scan_finished = True

    state = store.states.get(fixture.day) or {}
    skipped = dict(state.get("skipped") or {})
    decision = _live_decision_class(fixture, result, state)
    fallback_ran = bool(fixture.fallback and result.get("status") in ("picked", "no_pick")
                        and state.get("pick_type") != PICK_STRICT)
    symbols: dict[str, Any] = {}
    for sym in fixture.watchlist:
        strict = captured.get((sym, PASS_STRICT))
        fallback = captured.get((sym, PASS_FALLBACK))
        info = {
            "reason": UNKNOWN,
            "features": _unknown_features(),
            "rank": None,
            "fallback_reason": None,
            "fallback_features": _unknown_features(),
            "fallback_rank": None,
            "live_skipped": skipped.get(sym),
            "evaluated": strict is not None,
            "evaluated_fallback": fallback is not None,
        }
        if decision in (DENIED, ERROR):
            info["reason"] = decision
            info["fallback_reason"] = decision if fixture.fallback else None
            symbols[sym] = info
            continue
        if strict is None:
            skipped_reason = skipped.get(sym)
            if fixture.live_hide_today:
                info["reason"] = UNAVAILABLE
                if fixture.fallback:
                    info["fallback_reason"] = UNAVAILABLE
            elif skipped_reason == "incomplete opening range":
                info["reason"] = INCOMPLETE_OR
            else:
                info["reason"] = UNKNOWN
            symbols[sym] = info
            continue
        _, rng, last, or_vols, dollar, prev_close, scan = strict
        reason, feats = _features_from_eval(rng, last, or_vols, dollar, prev_close, scan)
        info["reason"] = reason
        info["features"] = feats
        info["or_vols"] = or_vols
        info["dollar_vols"] = dollar
        if fallback is not None:
            _, fb_rng, fb_last, fb_or, fb_dv, fb_prev, fb_scan = fallback
            fb_reason, fb_feats = _features_from_eval(fb_rng, fb_last, fb_or, fb_dv, fb_prev, fb_scan)
            info["fallback_reason"] = fb_reason
            info["fallback_features"] = fb_feats
        symbols[sym] = info

    ranked_syms = [c["symbol"] for c in (state.get("candidates") or [])]
    for i, sym in enumerate(ranked_syms, start=1):
        if sym in symbols:
            symbols[sym]["rank"] = i
    fallback_ranked = [c["symbol"] for c in (state.get("fallback_candidates") or [])]
    for i, sym in enumerate(fallback_ranked, start=1):
        if sym in symbols:
            symbols[sym]["fallback_rank"] = i
    pick = state.get("symbol") if state.get("phase") == "watching" else None
    pick_type = state.get("pick_type") if pick else None
    for sym, info in symbols.items():
        skipped_reason = skipped.get(sym)
        if skipped_reason and "not tradable" in skipped_reason:
            info["reason"] = INELIGIBLE
            if info.get("fallback_reason") == QUALIFIED:
                info["fallback_reason"] = INELIGIBLE
        elif (skipped_reason == "incomplete opening range"
              and info.get("reason") not in (DENIED, ERROR, UNAVAILABLE)
              and not fixture.live_hide_today):
            info["reason"] = INCOMPLETE_OR
    return {
        "path": "live",
        "result": result,
        "state_outcome": state.get("outcome") or state.get("phase"),
        "symbols": symbols,
        "ranked": ranked_syms,
        "fallback_ranked": fallback_ranked,
        "fallback_ran": fallback_ran,
        "pick": pick,
        "pick_type": pick_type,
        "decision_class": decision,
        "scan_outcome": result.get("status"),
        "skipped": skipped,
        "captured_evaluate_calls": len(captured),
        "captured_keys": sorted(f"{sym}:{pas}" for sym, pas in captured),
        "eligibility": "live reads broker get_asset tradable and fractionable at scan time",
        "orders_submitted": 0,
        "data": data,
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
            disagreements.append({"kind": "reason", "pass": PASS_STRICT, "symbol": sym,
                                  "live": lv.get("reason"), "backtest": bt.get("reason")})
        if lv.get("rank") != bt.get("rank"):
            disagreements.append({"kind": "rank", "pass": PASS_STRICT, "symbol": sym,
                                  "live": lv.get("rank"), "backtest": bt.get("rank")})
        lf, bf = lv.get("features") or {}, bt.get("features") or {}
        for key in FEATURE_KEYS:
            if lf.get(key) is None and bf.get(key) is None:
                continue
            delta = _num_delta(lf.get(key), bf.get(key))
            if delta is None:
                continue
            feature_rows.append({"symbol": sym, "feature": key, "pass": PASS_STRICT, **delta})
            if not delta.get("match"):
                disagreements.append({"kind": "feature", "pass": PASS_STRICT, "symbol": sym,
                                      "feature": key, **delta})
    fallback_both = bool(live_obs.get("fallback_ran") and bt_obs.get("fallback_ran"))
    if fixture.fallback and live_obs.get("fallback_ran") != bt_obs.get("fallback_ran"):
        disagreements.append({"kind": "fallback_stage",
                              "live_ran": live_obs.get("fallback_ran"),
                              "backtest_ran": bt_obs.get("fallback_ran")})
    if fallback_both:
        for sym in symbols:
            lv = live_obs["symbols"].get(sym) or {}
            bt = bt_obs["symbols"].get(sym) or {}
            if lv.get("fallback_reason") != bt.get("fallback_reason"):
                disagreements.append({"kind": "reason", "pass": PASS_FALLBACK, "symbol": sym,
                                      "live": lv.get("fallback_reason"),
                                      "backtest": bt.get("fallback_reason")})
            if lv.get("fallback_rank") != bt.get("fallback_rank"):
                disagreements.append({"kind": "rank", "pass": PASS_FALLBACK, "symbol": sym,
                                      "live": lv.get("fallback_rank"),
                                      "backtest": bt.get("fallback_rank")})
            lf, bf = lv.get("fallback_features") or {}, bt.get("fallback_features") or {}
            for key in FEATURE_KEYS:
                if lf.get(key) is None and bf.get(key) is None:
                    continue
                delta = _num_delta(lf.get(key), bf.get(key))
                if delta is None:
                    continue
                feature_rows.append({"symbol": sym, "feature": key, "pass": PASS_FALLBACK, **delta})
                if not delta.get("match"):
                    disagreements.append({"kind": "feature", "pass": PASS_FALLBACK, "symbol": sym,
                                          "feature": key, **delta})
    live_class = live_obs.get("decision_class") or UNKNOWN
    bt_class = bt_obs.get("decision_class") or UNKNOWN
    comparable = live_class in COMPARABLE_DECISIONS and bt_class in COMPARABLE_DECISIONS
    decision_match = comparable and live_class == bt_class and live_obs.get("pick") == bt_obs.get("pick")
    if not comparable:
        disagreements.append({"kind": "unavailable", "live_class": live_class, "backtest_class": bt_class})
    elif not decision_match:
        disagreements.append({"kind": "decision", "live_pick": live_obs.get("pick"),
                              "backtest_pick": bt_obs.get("pick"),
                              "live_class": live_class, "backtest_class": bt_class})
    if live_obs.get("ranked") != bt_obs.get("ranked"):
        disagreements.append({"kind": "ranked_list", "pass": PASS_STRICT,
                              "live": live_obs.get("ranked"), "backtest": bt_obs.get("ranked")})
    if fallback_both and live_obs.get("fallback_ranked") != bt_obs.get("fallback_ranked"):
        disagreements.append({"kind": "ranked_list", "pass": PASS_FALLBACK,
                              "live": live_obs.get("fallback_ranked"),
                              "backtest": bt_obs.get("fallback_ranked")})
    rank_match = live_obs.get("ranked") == bt_obs.get("ranked") and (
        not fallback_both or live_obs.get("fallback_ranked") == bt_obs.get("fallback_ranked"))
    if fixture.fallback and live_obs.get("fallback_ran") != bt_obs.get("fallback_ran"):
        rank_match = False
    n_feature_mismatch = sum(1 for r in feature_rows if not r.get("match"))
    n_reason_mismatch = sum(1 for d in disagreements if d["kind"] == "reason")
    return {
        "feature_rows": feature_rows,
        "disagreements": disagreements,
        "comparable": comparable,
        "decision_match": decision_match,
        "rank_match": rank_match,
        "parity_match": comparable and decision_match and rank_match,
        "parity_match_means": "decision and ranking parity; feature and reason mismatches are counted separately",
        "fallback_compared": fallback_both,
        "live_class": live_class,
        "backtest_class": bt_class,
        "n_feature_mismatch": n_feature_mismatch,
        "n_reason_mismatch": n_reason_mismatch,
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
            "backtest_fallback_reason": bt.get("fallback_reason"),
            "live_fallback_reason": lv.get("fallback_reason"),
            "live_skipped": lv.get("live_skipped"),
            "rank_expected": bt.get("rank"),
            "rank_observed": lv.get("rank"),
            "fallback_rank_expected": bt.get("fallback_rank"),
            "fallback_rank_observed": lv.get("fallback_rank"),
            "fallback_expected": {k: (bt.get("fallback_features") or {}).get(k) for k in FEATURE_KEYS},
            "fallback_observed": {k: (lv.get("fallback_features") or {}).get(k) for k in FEATURE_KEYS},
            "evaluated_observed": lv.get("evaluated"),
            "evaluated_fallback_observed": lv.get("evaluated_fallback"),
        })
    skipped_reason = None
    live_class = live_obs.get("decision_class")
    if live_obs.get("pick") is None:
        skipped_reason = live_class if live_class in (DENIED, ERROR, UNKNOWN, UNAVAILABLE) else NO_PICK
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
        "decision_class_expected": bt_obs.get("decision_class"),
        "decision_class_observed": live_obs.get("decision_class"),
        "ranked_expected": bt_obs.get("ranked"),
        "ranked_observed": live_obs.get("ranked"),
        "fallback_ranked_expected": bt_obs.get("fallback_ranked"),
        "fallback_ranked_observed": live_obs.get("fallback_ranked"),
        "fallback_ran_expected": bt_obs.get("fallback_ran"),
        "fallback_ran_observed": live_obs.get("fallback_ran"),
        "scan_outcome_expected": bt_obs.get("scan_outcome"),
        "scan_outcome_observed": live_obs.get("scan_outcome"),
        "skipped_reason": skipped_reason,
        "symbols": symbols,
        "parity": {
            "comparable": comparison["comparable"],
            "decision_match": comparison["decision_match"],
            "rank_match": comparison["rank_match"],
            "parity_match": comparison["parity_match"],
            "parity_match_means": comparison["parity_match_means"],
            "fallback_compared": comparison["fallback_compared"],
            "n_disagreements": comparison["n_disagreements"],
            "n_feature_mismatch": comparison["n_feature_mismatch"],
            "n_reason_mismatch": comparison["n_reason_mismatch"],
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
        "live": {k: live_obs[k] for k in ("pick", "pick_type", "ranked", "fallback_ranked", "fallback_ran",
                                          "skipped", "result", "eligibility", "state_outcome", "decision_class",
                                          "scan_outcome", "captured_evaluate_calls") if k in live_obs},
        "backtest": {k: bt_obs[k] for k in ("pick", "pick_type", "ranked", "fallback_ranked", "fallback_ran",
                                            "eligibility", "decision_class", "scan_outcome")},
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
    comparable = [r for r in rows if r["comparison"]["comparable"]]
    unavailable = [r["fixture"] for r in rows if not r["comparison"]["comparable"]]
    decision_matches = sum(1 for r in comparable if r["comparison"]["decision_match"])
    decision_mismatches = sum(1 for r in comparable if not r["comparison"]["decision_match"])
    parity_matches = sum(1 for r in comparable if r["comparison"]["parity_match"])
    parity_mismatches = sum(1 for r in comparable if not r["comparison"]["parity_match"])
    return {
        "baseline": baseline_inputs(),
        "head": head,
        "fixtures": rows,
        "summary": {
            "n_fixtures": len(rows),
            "comparable_sessions": len(comparable),
            "decision_matches": decision_matches,
            "decision_mismatches": decision_mismatches,
            "parity_matches": parity_matches,
            "parity_mismatches": parity_mismatches,
            "unavailable_sessions": len(unavailable),
            "unavailable_fixtures": unavailable,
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
        f"fixtures: {report['summary']['n_fixtures']}; comparable: {report['summary']['comparable_sessions']}; "
        f"decision matches: {report['summary']['decision_matches']}; "
        f"mismatches: {report['summary']['decision_mismatches']}; "
        f"parity matches: {report['summary']['parity_matches']}; "
        f"unavailable: {report['summary']['unavailable_sessions']}; "
        f"deterministic: {report['summary']['deterministic']}",
        "historical/paper evidence: unavailable (see research note)",
        "",
    ]
    for row in report["fixtures"]:
        c = row["comparison"]
        if not c["comparable"]:
            flag = "UNAVAILABLE"
        else:
            flag = "MATCH" if c["parity_match"] else "DISAGREE"
        lines.append(f"{row['fixture']}: {flag} live={row['live'].get('decision_class')}/"
                     f"{row['live'].get('pick')} backtest={row['backtest'].get('decision_class')}/"
                     f"{row['backtest'].get('pick')} "
                     f"feature_mismatches={c['n_feature_mismatch']} reason_mismatches={c['n_reason_mismatch']} "
        f"disagreements={c['n_disagreements']}")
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
