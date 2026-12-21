"""Command-line interface: ``python -m paperpilot [CSV] [options]``."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from paperpilot.backtest import CostModel, PeriodReport, rule_name, run_period, split_periods
from paperpilot.strategy import CADENCES
from paperpilot.data import DataError, load_csv

DEFAULT_CSV = Path(__file__).resolve().parent.parent / "data" / "synthetic_spy_daily.csv"

SYNTHETIC_BANNER = (
    "*" * 78 + "\n"
    "* SYNTHETIC DATA: these prices are randomly generated, NOT real SPY history. *\n"
    "* Results below demonstrate the mechanics only and say nothing about SPY.   *\n"
    + "*" * 78
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="paperpilot",
        description=(
            "Backtest the 200-day-average rule (hold SPY if the signal close is above its "
            "200-day average, else cash; fill at the next session's open) against "
            "buy-and-hold, with the signal taken on the week's last close (weekly), on every "
            "close (daily), or both. Simulation only: no broker, no orders."
        ),
    )
    p.add_argument("csv", nargs="?", default=str(DEFAULT_CSV),
                   help="daily OHLC CSV (default: bundled synthetic demo data)")
    p.add_argument("--capital", type=float, default=500.0, help="starting simulated dollars (default 500)")
    p.add_argument("--cost-bps", type=float, default=5.0,
                   help="spread+slippage per trade, basis points of notional (default 5)")
    p.add_argument("--commission", type=float, default=0.0, help="flat dollars per trade (default 0)")
    p.add_argument("--stress-factor", type=float, default=2.0,
                   help="multiplier for the cost stress test (default 2 = doubled costs)")
    p.add_argument("--cadence", choices=[*CADENCES, "both"], default="both",
                   help="signal on the week's last close (weekly), on every close (daily), or "
                        "simulate both side by side (default)")
    p.add_argument("--window", type=int, default=200, help="moving-average length in sessions (default 200)")
    p.add_argument("--test-start", type=date.fromisoformat, default=None,
                   help="first date of the held-out test period (YYYY-MM-DD)")
    p.add_argument("--test-fraction", type=float, default=0.3,
                   help="held-out share of tradable sessions when --test-start is not given (default 0.3)")
    p.add_argument("--dividends", choices=["auto", "cash", "none"], default="auto",
                   help="cash: credit the CSV's Dividend column to holders (both accounts); "
                        "none: price only; auto: cash if the column exists (default)")
    p.add_argument("--reinvest-dividends", action="store_true",
                   help="sweep dividend cash back into SPY at the next open while holding (both "
                        "accounts). Off by default, so the rule only trades when its signal changes")
    p.add_argument("--extra-closure", type=date.fromisoformat, action="append", default=[],
                   metavar="YYYY-MM-DD",
                   help="unscheduled exchange closure missing from the built-in NYSE calendar "
                        "(repeatable)")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON instead of tables")
    return p


def _fmt_pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def render_text(reports: list[PeriodReport], header: list[str]) -> str:
    lines = list(header)
    for rep in reports:
        lines.append("")
        lines.append(f"== {rep.period.label.upper()}: {rep.start} -> {rep.end} "
                     f"({rep.period.end - rep.period.start + 1} sessions) ==")
        lines.append(f"{'scenario':<12} {'account':<18} {'net return':>11} {'max DD':>9} "
                     f"{'end value':>11} {'switches':>8} {'fills':>6} {'costs':>9} {'divs':>8}")
        for scen, accounts in rep.results.items():
            for name, r in accounts.items():
                lines.append(
                    f"{scen:<12} {name:<18} {_fmt_pct(r.net_return):>11} "
                    f"{-r.max_drawdown * 100:>8.2f}% ${r.final_value:>10.2f} "
                    f"{r.switches:>8} {len(r.trades):>6} ${r.total_costs:>8.2f} ${r.dividends:>7.2f}"
                )
            b = accounts["buy and hold"]
            for name, s in accounts.items():
                if name == "buy and hold":
                    continue
                dd_gap = (b.max_drawdown - s.max_drawdown) * 100
                dd_word = "shallower" if dd_gap >= 0 else "deeper"
                label = name.split()[0] + " minus B&H"
                lines.append(f"{'':<12} {label:<18} "
                             f"{(s.net_return - b.net_return) * 100:>+10.2f}pp "
                             f"(rule max DD {abs(dd_gap):.2f}pp {dd_word})")
    lines.append("")
    lines.append("Periods are simulated independently from the same starting capital; "
                 "held-out results are never combined with in-sample results.")
    return "\n".join(lines)


def to_json(reports: list[PeriodReport], meta: dict) -> str:
    out = {"meta": meta, "periods": []}
    for rep in reports:
        per = {"label": rep.period.label, "start": str(rep.start), "end": str(rep.end), "scenarios": {}}
        for scen, accounts in rep.results.items():
            per["scenarios"][scen] = {
                name: {
                    "net_return": r.net_return,
                    "max_drawdown": r.max_drawdown,
                    "final_value": r.final_value,
                    "fills": len(r.trades),
                    "switches": r.switches,
                    "total_costs": r.total_costs,
                    "dividends": r.dividends,
                    "trades": [
                        {"signal_date": str(t.signal_date) if t.signal_date else None,
                         "fill_date": str(t.fill_date), "side": t.side, "price": t.price,
                         "shares": t.shares, "cost": t.cost, "reason": t.reason}
                        for t in r.trades
                    ],
                }
                for name, r in accounts.items()
            }
        out["periods"].append(per)
    return json.dumps(out, indent=2)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        data = load_csv(args.csv, args.extra_closure)
    except (OSError, DataError) as exc:
        print(f"error: cannot load {args.csv}: {exc}", file=sys.stderr)
        return 2

    if args.dividends == "auto":
        use_divs = data.has_dividend_column
    elif args.dividends == "cash":
        if not data.has_dividend_column:
            print("error: --dividends cash needs a Dividend column in the CSV", file=sys.stderr)
            return 2
        use_divs = True
    else:
        use_divs = False

    try:
        in_sample, test = split_periods(data.bars, args.window, args.test_start, args.test_fraction)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    costs = CostModel(bps=args.cost_bps, commission=args.commission)
    cadences = CADENCES if args.cadence == "both" else (args.cadence,)
    reports = [
        run_period(data, per, capital=args.capital, costs=costs, stress_factor=args.stress_factor,
                   dividends=use_divs, window=args.window, reinvest_dividends=args.reinvest_dividends,
                   cadences=cadences)
        for per in (in_sample, test)
    ]

    if not use_divs:
        div_note = "price return only, no dividends (both accounts)"
    elif args.reinvest_dividends:
        div_note = ("cash dividends credited on ex-date to SPY holders and reinvested at the next open "
                    "while holding (both accounts; these buys happen without a signal change)")
    else:
        div_note = ("cash dividends credited on ex-date to SPY holders and kept as cash, "
                    "not reinvested (both accounts)")
    meta = {
        "csv": str(args.csv),
        "synthetic": data.synthetic,
        "capital": args.capital,
        "costs": {"bps": args.cost_bps, "commission": args.commission},
        "stress_factor": args.stress_factor,
        "window": args.window,
        "cadences": list(cadences),
        "accounts": [rule_name(c) for c in cadences] + ["buy and hold"],
        "dividends": div_note,
    }
    if args.json:
        print(to_json(reports, meta))
        return 0

    header = []
    if data.synthetic:
        header.append(SYNTHETIC_BANNER)
    header += [
        f"data: {args.csv}" + ("  [SYNTHETIC]" if data.synthetic else ""),
        f"capital: ${args.capital:,.2f} per period | rule: signal close vs {args.window}-day SMA, "
        "fill at next open | " + "; ".join(
            {"weekly": "weekly = week's last close", "daily": "daily = every close"}[c] for c in cadences),
        f"costs: base {args.cost_bps:g} bps + ${args.commission:g}/trade; stress = {args.stress_factor:g}x "
        "| exit cost charged at period end if holding",
        f"dividends: {div_note}",
    ]
    print(render_text(reports, header))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
