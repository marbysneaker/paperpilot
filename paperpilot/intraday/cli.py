"""``python -m paperpilot.intraday [DIR] [options]``: intraday backtest report.

Simulation only: no broker, no orders.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, time
from pathlib import Path

from paperpilot.intraday.backtest import BENCHMARK, Costs, PeriodReport, run_period, split_periods, trading_dates
from paperpilot.intraday.bars import BarError, load_dir
from paperpilot.intraday.strategy import RuleConfig, ScanConfig
from paperpilot.intraday.synthetic import DEMO_SYMBOLS, synthetic_universe

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DIR = ROOT / "data" / "minute"
# Fixed watchlist of liquid US names, chosen in Dec 2026. Today's large caps were
# not all large or liquid in earlier years, so a backtest on this list carries
# some survivorship bias in their favour; judge it on the held-out period and
# against the SPY-only version of the same rule.
DEFAULT_WATCHLIST = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD"]

SYNTHETIC_BANNER = (
    "*" * 78 + "\n"
    "* SYNTHETIC MINUTE BARS: randomly generated, NOT real market data.          *\n"
    "* Results below demonstrate the mechanics only and say nothing about        *\n"
    "* how the strategy would have done.                                         *\n"
    + "*" * 78
)


def _hhmm(text: str) -> time:
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected HH:MM, got {text!r}") from None


def _positive(text: str) -> float:
    v = float(text)
    if not v > 0:
        raise argparse.ArgumentTypeError("must be positive")
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m paperpilot.intraday",
        description="Backtest a long-only 15-minute opening-range breakout on one-minute bars: a 9:45 "
                    "scanner over a watchlist vs the same rule on SPY only vs buy-and-hold SPY. "
                    "Cash account, flat every close. Simulation only.",
    )
    p.add_argument("dir", nargs="?", default=str(DEFAULT_DIR),
                   help="folder with <SYMBOL>.csv minute files (default data/minute)")
    p.add_argument("--synthetic", action="store_true", help="use generated SYNTHETIC demo bars instead of files")
    p.add_argument("--watchlist", default=",".join(DEFAULT_WATCHLIST),
                   help="comma-separated symbols the scanner may pick (SPY is always loaded)")
    p.add_argument("--capital", type=_positive, default=500.0)
    p.add_argument("--loss-limit", type=_positive, default=25.0,
                   help="dollars a stop-out may lose: sets the position size (default 25)")
    p.add_argument("--range-minutes", type=int, default=15, help="opening range length (default 15)")
    p.add_argument("--last-entry", type=_hhmm, default=time(12, 0), help="no new entries from this time (default 12:00)")
    p.add_argument("--exit-buffer", type=int, default=5, help="exit this many minutes before the close (default 5)")
    p.add_argument("--target-r", type=float, default=0.0, help="profit target in multiples of the risk; 0 = off")
    p.add_argument("--cost-bps", type=float, default=1.0, help="fees per fill, bps of notional (default 1)")
    p.add_argument("--slippage", type=float, default=0.01, help="dollars per share per market/stop fill (default 0.01)")
    p.add_argument("--commission", type=float, default=0.0, help="dollars per fill (default 0)")
    p.add_argument("--stress-factor", type=float, default=2.0, help="cost multiplier for the stress run (default 2)")
    p.add_argument("--min-rel-volume", type=float, default=1.5)
    p.add_argument("--min-gap", type=float, default=0.0, help="minimum gap vs prior close, e.g. 0.005 = +0.5%%")
    p.add_argument("--min-price", type=float, default=5.0)
    p.add_argument("--min-dollar-volume", type=float, default=20_000_000.0)
    p.add_argument("--lookback", type=int, default=20, help="sessions of history for the scanner (default 20)")
    p.add_argument("--whole-shares", action="store_true", help="whole shares only (default: fractional)")
    p.add_argument("--test-start", type=date.fromisoformat, default=None)
    p.add_argument("--test-fraction", type=float, default=0.3)
    p.add_argument("--extra-closure", type=date.fromisoformat, action="append", default=[], metavar="YYYY-MM-DD")
    p.add_argument("--fallback", action="store_true",
                   help="add a 'scanner+fallback' account: on days the strict scan picks nothing, take the "
                        "top symbol by the looser fallback scan (no relative-volume or gap minimum); "
                        "strict and fallback trades are reported separately")
    p.add_argument("--early-exit", action="store_true",
                   help="backtest only: add an 'early exit' twin of each scanner account that also sells at the "
                        "next bar's open once a completed bar closes back at or below the opening-range high, "
                        "on the same entries, and compare the two exits; the live worker never uses it")
    p.add_argument("--json", action="store_true")
    return p


def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def _money(x: float | None) -> str:
    return "-" if x is None else f"${x:.2f}"


def render_comparison(scen: str, name: str, c: dict) -> list[str]:
    t, e = c["today"], c["early"]
    out = [f"{scen:<11} {name}: today's exit vs early exit on the same {c['matched']} entries "
           f"({c['changed']} left early, {c['same_size']} same size" + (
               f"; unpaired: {c['only_today']} today-only, {c['only_early']} early-only"
               if c["only_today"] or c["only_early"] else "") + ")"]
    for label, v in (("today's exit", t), ("early exit", e)):
        out.append(f"{'':<11}   {label:<13} P&L {_money(v['pnl']):>9}, {v['wins']:>3} wins, avg win "
                   f"{_money(v['avg_win']):>7}, avg loss {_money(v['avg_loss']):>7}, worst {_money(v['worst_trade']):>7}, "
                   f"fees+slip {_money(v['fees_and_slippage'])}, {v['minutes_held']:.0f} min held; size-free: "
                   f"{_money(v['per_share'])}/share, {_pct(v['return_per_entry'])} summed per entry")
    reasons = ", ".join(f"{k} {n}" for k, n in c["changed_today_reasons"].items()) or "none"
    out.append(f"{'':<11}   on the {c['changed']} changed trades: today {_money(c['changed_today_pnl'])} "
               f"({_money(c['changed_today_per_share'])}/share; today's exits: {reasons}), early "
               f"{_money(c['changed_early_pnl'])} ({_money(c['changed_early_per_share'])}/share); "
               f"{c['early_fill_gaps']} early fills after a data gap")
    return out


def render_text(reports: list[PeriodReport], header: list[str]) -> str:
    lines = list(header)
    width = max([17] + [len(n) for rep in reports for accts in rep.results.values() for n in accts])
    for rep in reports:
        ds = rep.period.dates
        lines += ["", f"== {rep.period.label.upper()}: {ds[0]} -> {ds[-1]} ({len(ds)} sessions) =="]
        lines.append(f"{'scenario':<11} {'account':<{width}} {'net return':>10} {'max DD':>8} {'end value':>10} "
                     f"{'worst day':>9} {'trades':>6} {'win %':>6} {'worst trade':>11} {'fees+slip':>9}")
        for scen, accts in rep.results.items():
            for name, r in accts.items():
                win = f"{r.win_rate * 100:5.1f}" if r.win_rate is not None else "    -"
                lines.append(f"{scen:<11} {name:<{width}} {_pct(r.net_return):>10} {-r.max_drawdown * 100:>7.2f}% "
                             f"${r.final_value:>9.2f} ${r.worst_day:>8.2f} {len(r.trades):>6} {win:>6} "
                             f"${r.worst_trade:>10.2f} ${r.fees + r.slippage_cost:>8.2f}")
                if name.startswith("scanner+fallback"):
                    for kind, v in r.by_pick_type().items():
                        lines.append(f"{'':<11}   {kind + ' picks':<15} {v['picks']:>4} picks, {v['trades']:>4} trades, "
                                     f"{v['wins']:>4} wins, P&L ${v['pnl']:>8.2f}, worst trade ${v['worst_trade']:.2f}")
        for scen, pairs in rep.exit_comparison.items():
            for name, c in pairs.items():
                lines += render_comparison(scen, name, c)
    lines += ["", "Each period starts from the same capital and is simulated on its own; held-out results are "
                  "never combined with in-sample results. Buy-and-hold is price only (no dividends)."]
    return "\n".join(lines)


def to_json(reports: list[PeriodReport], meta: dict) -> str:
    out = {"meta": meta, "periods": []}
    for rep in reports:
        per = {"label": rep.period.label, "start": str(rep.period.dates[0]), "end": str(rep.period.dates[-1]),
               "sessions": len(rep.period.dates), "scenarios": {}}
        for scen, accts in rep.results.items():
            per["scenarios"][scen] = {
                name: {
                    "net_return": r.net_return, "max_drawdown": r.max_drawdown, "final_value": r.final_value,
                    "worst_day": r.worst_day, "worst_trade": r.worst_trade, "win_rate": r.win_rate,
                    "trades": len(r.trades), "picks": r.picks, "fees": r.fees, "slippage": r.slippage_cost,
                    "by_pick_type": r.by_pick_type(),
                    "trade_list": [
                        {"symbol": t.symbol, "day": str(t.day), "signal": t.signal_ts.isoformat(),
                         "entry": t.entry_ts.isoformat(), "entry_price": t.entry_price,
                         "exit": t.exit_ts.isoformat(), "exit_price": t.exit_price, "shares": t.shares,
                         "stop": t.stop, "target": t.target, "reason": t.reason, "pnl": t.pnl,
                         "pick_type": t.pick_type, "fill_gap": t.fill_gap}
                        for t in r.trades
                    ],
                }
                for name, r in accts.items()
            }
        if rep.exit_comparison:
            per["exit_comparison"] = rep.exit_comparison
        out["periods"].append(per)
    return json.dumps(out, indent=2)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rule = RuleConfig(range_minutes=args.range_minutes, last_entry=args.last_entry,
                          exit_buffer_minutes=args.exit_buffer, target_r=args.target_r)
        scan = ScanConfig(lookback=args.lookback, min_history=min(10, args.lookback), min_price=args.min_price,
                          min_dollar_volume=args.min_dollar_volume, min_rel_volume=args.min_rel_volume,
                          min_gap=args.min_gap)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    watch = [s.strip().upper() for s in args.watchlist.split(",") if s.strip()]
    if BENCHMARK not in watch:
        watch.insert(0, BENCHMARK)
    if args.synthetic:
        universe = synthetic_universe()
        source = "SYNTHETIC demo bars (generated)"
    else:
        try:
            universe = load_dir(args.dir, watch, args.extra_closure)
        except (OSError, BarError) as exc:
            print(f"error: {exc}\n(try --synthetic for a demo)", file=sys.stderr)
            return 2
        source = args.dir
    synthetic = any(v.synthetic for v in universe.values())
    try:
        periods = split_periods(trading_dates(universe), args.lookback, args.test_start, args.test_fraction)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    costs = Costs(bps=args.cost_bps, slippage=args.slippage, commission=args.commission)
    reports = [run_period(universe, per, rule=rule, scan=scan, capital=args.capital, costs=costs,
                          stress_factor=args.stress_factor, loss_limit=args.loss_limit,
                          whole_shares=args.whole_shares, extra_closures=args.extra_closure,
                          fallback=args.fallback, early_exit=args.early_exit)
               for per in periods]
    meta = {
        "source": source, "synthetic": synthetic, "watchlist": sorted(universe), "capital": args.capital,
        "loss_limit": args.loss_limit, "range_minutes": args.range_minutes, "last_entry": str(args.last_entry),
        "exit_buffer_minutes": args.exit_buffer, "target_r": args.target_r,
        "costs": {"bps": args.cost_bps, "slippage_per_share": args.slippage, "commission": args.commission},
        "stress_factor": args.stress_factor, "fallback": args.fallback, "early_exit": args.early_exit,
        "account": "cash, settled funds only (T+1), long only, flat every close",
    }
    if args.json:
        print(to_json(reports, meta))
        return 0
    header = [SYNTHETIC_BANNER] if synthetic else []
    header += [
        f"data: {source}" + ("  [SYNTHETIC]" if synthetic else ""),
        f"watchlist: {', '.join(sorted(universe))}",
        f"rule: {args.range_minutes}-min opening range breakout, buy the minute after a close above the range "
        f"high, stop at the range low, " + (f"target {args.target_r:g}R, " if args.target_r else "")
        + f"no entries from {args.last_entry:%H:%M}, out {args.exit_buffer} min before the close",
        f"scanner at 09:{30 + args.range_minutes:02d}: rel. opening volume >= {args.min_rel_volume:g}, "
        f"gap >= {args.min_gap * 100:+.1f}%, price >= ${args.min_price:g}, avg $vol >= "
        f"${args.min_dollar_volume / 1e6:g}M; top pick only",
        f"account: ${args.capital:,.2f} cash account (settled funds, T+1), long only, flat every close; "
        f"size so a stop-out loses <= ${args.loss_limit:g}",
        f"costs: {args.cost_bps:g} bps + ${args.slippage:g}/share slippage + ${args.commission:g}/fill; "
        f"stress = {args.stress_factor:g}x",
    ]
    print(render_text(reports, header))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
