"""SPY closing-hour momentum v2: offline backtest only (no broker, no orders, no AWS).

Rules locked by the group before any test (New York time; see docs/closing-momentum-v2.md):

- SPY only, long only, fractional shares, $500 starting cash, at most one entry a
  session, no leverage, shorts or re-entry.
- Signal: the 09:59 minute bar (09:59-10:00) closes above the previous regular
  session's close (the close of that session's last minute bar). Both prices come
  from the same file, so they carry the same price adjustment. Otherwise cash.
- Entry: buy at the 15:30 bar's open. The fill is that open plus slippage.
  Size = the smaller of (a) what available cash buys including the entry fee and
  (b) what keeps the planned stop loss plus planned entry and exit costs within
  ``loss_limit`` ($25).
- Stop: 1% below the actual simulated fill. Checked on the entry bar (after its
  open) and on every bar through 15:54. If a bar's low reaches the stop, the exit
  is at the stop, or at that bar's open if it opened below the stop, less slippage.
- Exit: the 15:55 bar's open, less slippage, if not stopped.
- Skipped (same rule on every feed, counted in the report): early-close sessions,
  sessions without the previous session's close, and sessions missing any minute
  bar from 09:30 through 15:55.
- Costs per side: ``bps`` of notional plus ``slippage`` dollars per share
  (defaults 1 bp and $0.01), and the same with both doubled.

Benchmarks over the same sessions: SPY bought with all cash at the first
session's 09:30 open (with costs), marked at each session's last close and sold
at the last session's close (with costs); and cash ($500, no interest).
Dividends are in the buy-and-hold result only if the bars were downloaded with
``--adjustment all``; otherwise the report says they are excluded.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from paperpilot.exchange_calendar import REGULAR_CLOSE, REGULAR_OPEN, is_session, session_close, sessions_between
from paperpilot.intraday.bars import BarError, MinuteBar, SymbolData, load_symbol_csv

SYMBOL = "SPY"
SIGNAL_BAR = time(9, 59)
ENTRY_BAR = time(15, 30)
EXIT_BAR = time(15, 55)
STOP_PCT = 0.01
FULL_SESSION_LAST = time(15, 55)   # every bar 09:30..15:55 must exist


@dataclass(frozen=True)
class Costs:
    bps: float = 1.0          # per side, of notional
    slippage: float = 0.01    # dollars per share, per side, against the trader

    def fee(self, notional: float) -> float:
        return notional * self.bps / 10_000.0

    def scaled(self, f: float) -> "Costs":
        return Costs(self.bps * f, self.slippage * f)


@dataclass(frozen=True)
class Trade:
    day: date
    prev_close: float
    signal_close: float
    entry: float          # fill incl. slippage
    stop: float
    shares: float
    exit: float           # fill incl. slippage
    reason: str           # "time" or "stop"
    exit_minute: str
    fees: float
    pnl: float            # after fees and slippage


@dataclass
class Result:
    label: str
    capital: float
    costs: Costs
    sessions: int = 0                     # sessions evaluated (not skipped)
    skipped: dict = field(default_factory=lambda: {"early_close": 0, "missing_prev_close": 0, "missing_bars": 0})
    signal_days: int = 0
    trades: list = field(default_factory=list)
    equity: list = field(default_factory=list)   # end-of-session equity, starting value first

    @property
    def end_value(self) -> float:
        return self.equity[-1]

    @property
    def net_return(self) -> float:
        return self.end_value / self.capital - 1.0

    @property
    def max_drawdown(self) -> float:
        return max_drawdown(self.equity)

    @property
    def win_rate(self) -> float | None:
        return sum(t.pnl > 0 for t in self.trades) / len(self.trades) if self.trades else None

    @property
    def stop_outs(self) -> int:
        return sum(t.reason == "stop" for t in self.trades)


def max_drawdown(values: list[float]) -> float:
    peak, worst = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def size_shares(entry: float, cash: float, loss_limit: float, costs: Costs) -> float:
    """Smaller of what cash buys including the entry fee, and what keeps the planned
    stop loss plus planned entry and exit costs (fees and exit slippage) within loss_limit."""
    stop = entry * (1 - STOP_PCT)
    stop_fill = max(stop - costs.slippage, 0.0)
    by_cash = cash / (entry * (1 + costs.bps / 10_000.0))
    # entry slippage is already inside `entry`; count it in the risk too
    loss_per_share = (entry - stop_fill) + costs.slippage + (entry + stop_fill) * costs.bps / 10_000.0
    by_risk = loss_limit / loss_per_share
    shares = min(by_cash, by_risk)
    return math.floor(shares * 1e6) / 1e6 if shares > 0 else 0.0


def previous_session(d: date, extra_closures=()) -> date:
    p = d - timedelta(days=1)
    while not is_session(p, extra_closures):
        p -= timedelta(days=1)
    return p


def session_bars(data: SymbolData, d: date) -> dict[time, MinuteBar]:
    return {b.ts.time(): b for b in data.days.get(d, [])}


def last_close(data: SymbolData, d: date) -> float | None:
    """Close of the session's final minute bar; None if that bar is missing."""
    final = (datetime.combine(d, session_close(d)) - timedelta(minutes=1)).time()
    b = session_bars(data, d).get(final)
    return b.close if b else None


def full_minutes(d: date) -> list[time]:
    t, end, out = datetime.combine(d, REGULAR_OPEN), datetime.combine(d, FULL_SESSION_LAST), []
    while t <= end:
        out.append(t.time())
        t += timedelta(minutes=1)
    return out


def simulate_session(bars: dict[time, MinuteBar], d: date, prev_close: float, cash: float,
                     loss_limit: float, costs: Costs) -> Trade | None:
    sig = bars[SIGNAL_BAR].close
    if not sig > prev_close:
        return None
    eb = bars[ENTRY_BAR]
    entry = eb.open + costs.slippage
    shares = size_shares(entry, cash, loss_limit, costs)
    if shares <= 0:
        return None
    stop = entry * (1 - STOP_PCT)
    exit_px, reason, minute = None, "time", EXIT_BAR
    t = datetime.combine(d, ENTRY_BAR)
    while t.time() < EXIT_BAR:
        b = bars[t.time()]
        if b.low <= stop:
            # the entry bar's open is the fill, so on that bar only a later trade at or below the stop hits it
            raw = stop if t.time() == ENTRY_BAR else min(b.open, stop)
            exit_px, reason, minute = raw - costs.slippage, "stop", t.time()
            break
        t += timedelta(minutes=1)
    if exit_px is None:
        exit_px = bars[EXIT_BAR].open - costs.slippage
    exit_px = max(exit_px, 0.0)
    fees = costs.fee(shares * entry) + costs.fee(shares * exit_px)
    pnl = shares * (exit_px - entry) - fees
    return Trade(d, prev_close, sig, round(entry, 6), round(stop, 6), shares, round(exit_px, 6), reason,
                 minute.strftime("%H:%M"), round(fees, 6), pnl)


def run(data: SymbolData, start: date, end: date, *, capital: float = 500.0, loss_limit: float = 25.0,
        costs: Costs = Costs(), label: str = "") -> Result:
    res = Result(label, capital, costs, equity=[capital])
    cash = capital
    for d in sessions_between(start, end):
        if session_close(d) != REGULAR_CLOSE:
            res.skipped["early_close"] += 1
            continue
        prev = previous_session(d)
        prev_close = last_close(data, prev)
        if prev_close is None:
            res.skipped["missing_prev_close"] += 1
            continue
        bars = session_bars(data, d)
        if any(m not in bars for m in full_minutes(d)):
            res.skipped["missing_bars"] += 1
            continue
        res.sessions += 1
        if bars[SIGNAL_BAR].close > prev_close:
            res.signal_days += 1
        t = simulate_session(bars, d, prev_close, cash, loss_limit, costs)
        if t is not None:
            cash += t.pnl
            res.trades.append(t)
        res.equity.append(cash)
    return res


def buy_and_hold(data: SymbolData, start: date, end: date, *, capital: float = 500.0,
                 costs: Costs = Costs()) -> dict:
    """Buy at the first calendar session's 09:30 bar open, mark at each session's final
    minute close, sell at the last calendar session's final close. Never substitutes
    another minute: if the 09:30 bar or the final close is missing, the result is
    "unavailable" (no number). Missing interior closes leave the end value exact but
    the drawdown "approximate"; both are counted."""
    days = sessions_between(start, end)
    closes = {d: last_close(data, d) for d in days}
    missing = [d for d in days if closes[d] is None]
    out = {"sessions": len(days), "closes_present": len(days) - len(missing), "missing_closes": len(missing),
           "first_missing_close": missing[0].isoformat() if missing else None,
           "coverage": (len(days) - len(missing)) / len(days) if days else 0.0}
    first_bar = session_bars(data, days[0]).get(REGULAR_OPEN) if days else None
    problems = []
    if first_bar is None:
        problems.append(f"no 09:30 bar on the first session {days[0] if days else start}")
    if not days or closes[days[-1]] is None:
        problems.append(f"no final close on the last session {days[-1] if days else end}")
    if problems:
        return {**out, "status": "unavailable", "reason": "; ".join(problems),
                "end_value": None, "net_return": None, "max_drawdown": None}
    entry = first_bar.open + costs.slippage
    shares = capital / (entry * (1 + costs.bps / 10_000.0))
    leftover = capital - shares * entry - costs.fee(shares * entry)
    curve = [capital] + [shares * closes[d] + leftover for d in days if closes[d] is not None]
    exit_px = closes[days[-1]] - costs.slippage
    curve[-1] = shares * exit_px - costs.fee(shares * exit_px) + leftover
    return {**out, "status": "approximate" if missing else "ok",
            "reason": (f"{len(missing)} session close(s) missing; drawdown skips those sessions"
                       if missing else ""),
            "end_value": curve[-1], "net_return": curve[-1] / capital - 1.0, "max_drawdown": max_drawdown(curve)}


def read_adjustment(path: Path) -> str | None:
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.lstrip().startswith("#"):
                break
            for part in line.replace(")", " ").replace(",", " ").split():
                if part.startswith("adjustment="):
                    return part.split("=", 1)[1]
    return None


def report(data: SymbolData, start: date, end: date, *, capital: float, loss_limit: float, base: Costs,
           feed: str, adjustment: str | None) -> dict:
    out = {"strategy": "SPY closing-hour momentum v2", "feed": feed, "synthetic": data.synthetic,
           "start": start.isoformat(), "end": end.isoformat(), "adjustment": adjustment or "unknown",
           "dividends": "included (adjustment=all)" if adjustment == "all"
           else "EXCLUDED: bars are not dividend-adjusted, so buy-and-hold is price-only and an "
                "ex-dividend morning can read as a drop. Download with --adjustment all.",
           "runs": []}
    for name, c in (("normal costs", base), ("double costs", base.scaled(2))):
        r = run(data, start, end, capital=capital, loss_limit=loss_limit, costs=c, label=name)
        bh = buy_and_hold(data, start, end, capital=capital, costs=c)
        evaluable = r.sessions > 0
        strat = {"evaluable": evaluable,
                 "status": "ok" if evaluable else "NOT EVALUABLE: no eligible sessions (all skipped or no data)",
                 "end_value": round(r.end_value, 2) if evaluable else None,
                 "net_return": round(r.net_return, 6) if evaluable else None,
                 "max_drawdown": round(r.max_drawdown, 6) if evaluable else None,
                 "trades": len(r.trades),
                 "win_rate": None if r.win_rate is None else round(r.win_rate, 4),
                 "stop_outs": r.stop_outs,
                 "worst_trade": round(min((t.pnl for t in r.trades), default=0.0), 2),
                 "fees": round(sum(t.fees for t in r.trades), 2),
                 "slippage": round(sum(2 * t.shares * c.slippage for t in r.trades), 2)}
        out["runs"].append({
            "costs": name, "bps_per_side": c.bps, "slippage_per_share": c.slippage,
            "calendar_sessions": r.sessions + sum(r.skipped.values()),
            "sessions_evaluated": r.sessions, "skipped": dict(r.skipped), "signal_days": r.signal_days,
            "strategy": strat,
            "spy_buy_and_hold": {k: round(v, 6) if isinstance(v, float) else v for k, v in bh.items()},
            "cash": {"end_value": capital, "net_return": 0.0, "max_drawdown": 0.0, "note": "no interest assumed"},
        })
    return out


def format_report(rep: dict) -> str:
    pct = lambda x: "n/a" if x is None else f"{x * 100:+.2f}%"
    usd = lambda x: "n/a" if x is None else f"${x:.2f}"
    lines = []
    if rep["synthetic"]:
        lines.append("*** SYNTHETIC DATA: mechanics only, NOT market results ***")
    lines += [f"{rep['strategy']} | feed {rep['feed']} | {rep['start']} to {rep['end']}",
              f"Price adjustment: {rep['adjustment']}. Dividends: {rep['dividends']}", ""]
    for run_ in rep["runs"]:
        s, b, sk = run_["strategy"], run_["spy_buy_and_hold"], run_["skipped"]
        lines += [f"== {run_['costs']} ({run_['bps_per_side']:g} bp + ${run_['slippage_per_share']:.2f}/share per side)",
                  f"Calendar sessions {run_['calendar_sessions']}; evaluated {run_['sessions_evaluated']}; "
                  f"skipped {sum(sk.values())} (early close {sk['early_close']}, missing previous close "
                  f"{sk['missing_prev_close']}, missing bars {sk['missing_bars']}); signal days {run_['signal_days']}"]
        if not s["evaluable"]:
            lines.append(f"Closing momentum: {s['status']}. No return is reported; this feed can't be judged.")
        lines += [f"{'':22}{'net return':>11}{'end value':>11}{'max DD':>9}{'trades':>8}{'win %':>7}{'stops':>7}",
                  f"{'Closing momentum':22}{pct(s['net_return']):>11}{usd(s['end_value']):>11}"
                  f"{pct(s['max_drawdown']):>9}{s['trades']:>8}"
                  f"{'-' if s['win_rate'] is None else format(s['win_rate'] * 100, '.1f'):>7}{s['stop_outs']:>7}",
                  f"{'SPY buy and hold':22}{pct(b['net_return']):>11}{usd(b['end_value']):>11}"
                  f"{pct(b['max_drawdown']):>9}{'-':>8}{'-':>7}{'-':>7}",
                  f"{'Cash (no interest)':22}{pct(0.0):>11}{usd(run_['cash']['end_value']):>11}"
                  f"{pct(0.0):>9}{'-':>8}{'-':>7}{'-':>7}",
                  f"Buy and hold: {b['status'].upper()}"
                  + (f" ({b['reason']})" if b['reason'] else "")
                  + f"; closes present {b['closes_present']}/{b['sessions']} ({b['coverage'] * 100:.1f}%)"
                  + (f", first missing {b['first_missing_close']}" if b['first_missing_close'] else ""),
                  f"Worst trade ${s['worst_trade']:.2f}; strategy fees ${s['fees']:.2f} + slippage ${s['slippage']:.2f}",
                  ""]
    lines.append("Simulation only: no broker, no orders.")
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m paperpilot.intraday.closing_momentum",
                                description="SPY closing-hour momentum v2 backtest (offline, no orders).")
    p.add_argument("data_dir", type=Path, help="folder holding SPY.csv from scripts/download_minute_bars.py")
    p.add_argument("--feed", required=True, choices=("sip", "iex", "synthetic"), help="label for the report")
    p.add_argument("--start", type=date.fromisoformat, help="first session to trade (default: first in file)")
    p.add_argument("--end", type=date.fromisoformat, help="last session to trade (default: last in file)")
    p.add_argument("--capital", type=float, default=500.0)
    p.add_argument("--loss-limit", type=float, default=25.0)
    p.add_argument("--json", type=Path, help="also write the report as JSON here")
    a = p.parse_args(argv)
    path = a.data_dir / f"{SYMBOL}.csv"
    try:
        data = load_symbol_csv(path, SYMBOL)
    except (OSError, BarError) as exc:
        print(f"Cannot load {path}: {exc}", file=sys.stderr)
        return 1
    start, end = a.start or data.dates[0], a.end or data.dates[-1]
    if start > end:
        p.error("--start is after --end")
    rep = report(data, start, end, capital=a.capital, loss_limit=a.loss_limit, base=Costs(),
                 feed=a.feed, adjustment=read_adjustment(path))
    print(format_report(rep))
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
