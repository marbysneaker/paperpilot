"""Run one declared experiment spec and append its result to the trial registry (#27).

    python -m research.run_experiment research/experiments/EXP-001-....json --window development
    python -m research.run_experiment SPEC --window last_look            # once per experiment
    python -m research.run_experiment SPEC --window development --data-dir D:/paperpilot/data/minute-iex

Simulation only: no broker, no keys, no orders. It reuses the intraday backtest unchanged
(``paperpilot.intraday.backtest.run_period``) and changes nothing under ``paperpilot/``.

There are no strategy flags on purpose. Every setting comes from the spec, which must already
be declared (``python -m research.registry declare SPEC``) with the same config hash, so a run
cannot drift from what was declared. ``paperpilot.intraday``'s own CLI gives every flag a
default, so it cannot tell a flag that was passed from one left alone; this runner avoids
that by having none. ``--data-dir`` only says where the files are: their content is hashed
into the run line.

The window is the spec's explicit start and end dates. The scanner's history comes from the
sessions before the start, so the data must hold at least ``lookback`` sessions before it.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys
from datetime import date, time
from pathlib import Path

from paperpilot.exchange_calendar import sessions_between
from paperpilot.intraday.backtest import BENCHMARK, Costs, Period, run_period, trading_dates
from paperpilot.intraday.bars import BarError, load_dir
from paperpilot.intraday.strategy import RuleConfig, ScanConfig

from research import registry as reg

ROOT = Path(__file__).resolve().parent.parent
SCANNER_FALLBACK = "scanner+fallback"
SCANNER = "scanner ORB"
BOOTSTRAP_DRAWS = 10_000
BOOTSTRAP_SEED = 27


def window_period(dates: list[date], start: date, end: date, lookback: int, label: str,
                  extra_closures=()) -> Period:
    """The sessions in [start, end], after checking the data covers the whole window.

    The scanner needs ``lookback`` sessions before ``start``, and the data must reach the last
    exchange session on or before ``end``. Sessions missing inside the window are left to the
    backtest, which reports them as it always has.
    """
    expected = sessions_between(start, end, extra_closures)
    if not expected:
        raise reg.SpecError(f"no exchange sessions between {start} and {end}")
    inside = [d for d in dates if start <= d <= end]
    if not inside:
        raise reg.SpecError(f"no sessions in the data between {start} and {end}")
    before = sum(d < start for d in dates)
    if before < lookback:
        raise reg.SpecError(f"the data has {before} sessions before {start}; the scanner needs {lookback}")
    if inside[0] > expected[0]:
        raise reg.SpecError(f"the data starts the window on {inside[0]}, after its first session {expected[0]}")
    if inside[-1] < expected[-1]:
        raise reg.SpecError(f"the data ends the window on {inside[-1]}, before its last session {expected[-1]}")
    return Period(label, tuple(inside))


def trade_r(t) -> float | None:
    """Profit as a multiple of the planned loss: pnl / (shares x (entry - stop))."""
    risk = t.shares * (t.entry_price - t.stop)
    return t.pnl / risk if risk > 0 else None


def session_r(result, dates: tuple[date, ...]) -> list[float]:
    """R on a session with a trade, 0 on one without."""
    by_day = {t.day: trade_r(t) for t in result.trades}
    return [by_day.get(d) or 0.0 for d in dates]


def week_block_ci(values: list[float], dates: tuple[date, ...], draws: int = BOOTSTRAP_DRAWS,
                  seed: int = BOOTSTRAP_SEED) -> tuple[float, float] | None:
    """95% bootstrap interval on the mean, resampling whole ISO weeks (strategy-plan section 2)."""
    weeks: dict[tuple[int, int], list[float]] = {}
    for v, d in zip(values, dates):
        weeks.setdefault(d.isocalendar()[:2], []).append(v)
    blocks = list(weeks.values())
    if len(blocks) < 2:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(draws):
        pick = [x for _ in blocks for x in rng.choice(blocks)]
        means.append(sum(pick) / len(pick))
    means.sort()
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def daily_sharpe(result) -> float | None:
    """Annualised Sharpe of the account's session returns (for a later deflated Sharpe)."""
    prev, rets = result.capital, []
    for _, v in result.equity:
        rets.append(v / prev - 1.0 if prev else 0.0)
        prev = v
    if len(rets) < 2:
        return None
    sd = statistics.stdev(rets)
    return statistics.mean(rets) / sd * math.sqrt(252) if sd > 0 else None


def build(spec: dict) -> dict:
    cfg = spec["config"]
    r, s, c = cfg["rule"], cfg["scan"], cfg["costs"]
    return {
        "rule": RuleConfig(range_minutes=r["range_minutes"], last_entry=time.fromisoformat(r["last_entry"]),
                           exit_buffer_minutes=r["exit_buffer_minutes"], target_r=r["target_r"]),
        "scan": ScanConfig(lookback=s["lookback"], min_history=s["min_history"], min_price=s["min_price"],
                           min_dollar_volume=s["min_dollar_volume"], min_rel_volume=s["min_rel_volume"],
                           min_gap=s["min_gap"]),
        "costs": Costs(bps=c["bps"], slippage=c["slippage"], commission=c["commission"]),
        "extra": [date.fromisoformat(x) for x in cfg["extra_closures"]],
    }


def run(spec_path: str | Path, window: str, *, data_dir: str | Path | None = None,
        override_reason: str | None = None, registry_path: str | Path = reg.REGISTRY_PATH,
        commit: str | None = None) -> dict:
    spec = reg.load_spec(spec_path)
    lines = reg.read_registry(registry_path)
    decl = reg.declaration(lines, spec["id"])
    if decl is None:
        raise reg.SpecError(f"{spec['id']} is not declared; run `python -m research.registry declare` first")
    digest = reg.config_sha256(spec)
    if decl["config_sha256"] != digest:
        raise reg.SpecError(f"{spec['id']}: spec no longer matches its declaration "
                            f"({digest[:12]} vs {decl['config_sha256'][:12]}); a changed spec needs a new id")
    windows = reg.check_windows(spec["windows"])
    if window not in windows:
        raise reg.SpecError(f"{spec['id']} declares no {window} window")
    last_look = window == "last_look"
    if last_look:
        done = [ln for ln in lines if ln["kind"] == "run" and ln["id"] == spec["id"] and ln["last_look"]]
        if done and not override_reason:
            raise reg.SpecError(f"{spec['id']} already had its last look ({done[0]['run_at']}); "
                                "a second one needs --override-last-look REASON, which is logged")
    elif override_reason:
        raise reg.SpecError("--override-last-look only applies to the last_look window")

    cfg, built = spec["config"], build(spec)
    watch = [x.strip().upper() for x in cfg["watchlist"]]
    if BENCHMARK not in watch:
        watch.insert(0, BENCHMARK)
    directory = Path(data_dir) if data_dir else ROOT / spec["data"]["dir"]
    try:
        universe = load_dir(directory, watch, built["extra"])
    except (OSError, BarError) as exc:
        raise reg.SpecError(f"cannot load {directory}: {exc}") from None
    if any(v.synthetic for v in universe.values()):
        raise reg.SpecError("synthetic bars cannot be registered as an experiment result")
    start, end = windows[window]
    period = window_period(trading_dates(universe), start, end, cfg["scan"]["lookback"], window,
                           built["extra"])
    report = run_period(universe, period, rule=built["rule"], scan=built["scan"], capital=cfg["capital"],
                        costs=built["costs"], stress_factor=cfg["stress_factor"], loss_limit=cfg["loss_limit"],
                        whole_shares=cfg["whole_shares"], extra_closures=built["extra"],
                        fallback=cfg["fallback"], early_exit=cfg["early_exit"])
    account = SCANNER_FALLBACK if cfg["fallback"] else SCANNER
    stress_label = next(k for k in report.results if k != "base")
    # The decision rule judges doubled costs, so the headline R figures are the stressed run's.
    stressed, base = report.results[stress_label][account], report.results["base"][account]
    rs = session_r(stressed, period.dates)
    rt = [x for x in (trade_r(t) for t in stressed.trades) if x is not None]
    ci = week_block_ci(rs, period.dates)
    line = {
        "kind": "run", "id": spec["id"], "run_at": reg.utc_now(),
        "commit": commit if commit is not None else reg.git_commit(),
        "config_sha256": digest, "data_manifest_sha256": reg.data_manifest_sha256(directory, list(universe)),
        "window": window, "window_start": str(start), "window_end": str(end), "last_look": last_look,
        "override_reason": override_reason, "sessions": len(period.dates), "trades": len(stressed.trades),
        "trade_rate": len(stressed.trades) / len(period.dates),
        "mean_r": sum(rt) / len(rt) if rt else None,
        "r_per_session": sum(rs) / len(rs),
        "ci_low": ci[0] if ci else None, "ci_high": ci[1] if ci else None,
        "sharpe": daily_sharpe(stressed),
        "net_return": base.net_return, "net_return_stressed": stressed.net_return,
        "max_drawdown": stressed.max_drawdown, "decision": "pending",
    }
    reg.append_line(line, registry_path)
    return line


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m research.run_experiment",
                                description="Run a declared experiment spec and log it in research/registry.jsonl.")
    p.add_argument("spec", help="research/experiments/EXP-nnn-<slug>.json")
    p.add_argument("--window", required=True, choices=reg.WINDOW_NAMES)
    p.add_argument("--data-dir", help="where the spec's minute files are, if not at its data.dir")
    p.add_argument("--override-last-look", metavar="REASON",
                   help="allow a second last-look run; the reason is written into the registry")
    args = p.parse_args(argv)
    try:
        line = run(args.spec, args.window, data_dir=args.data_dir, override_reason=args.override_last_look)
    except reg.SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    ci = "no interval" if line["ci_low"] is None else f"95% CI {line['ci_low']:+.3f} to {line['ci_high']:+.3f}"
    print(f"{line['id']} {line['window']} {line['window_start']}..{line['window_end']}: {line['sessions']} sessions, "
          f"{line['trades']} trades, R/session {line['r_per_session']:+.3f} at stressed costs ({ci}); "
          f"net {line['net_return']:+.2%} base, {line['net_return_stressed']:+.2%} stressed. Logged as pending.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
