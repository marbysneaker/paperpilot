"""Run one declared experiment spec and append its result to the trial registry (#27).

    python -m research.run_experiment research/experiments/EXP-001-....json --window development
    python -m research.run_experiment SPEC --window last_look            # once per experiment
    python -m research.run_experiment SPEC --window development --data-dir D:/paperpilot/data/minute-iex

Simulation only: no broker, no keys, no orders, nothing under ``paperpilot/`` changes.
Scoring is #44's measurement layer (``research/measurement.py``): its coverage mask, its
cost-aware planned loss and R, and its week-block intervals. There is one metric definition,
not two.

There are no strategy flags on purpose. Every setting comes from the spec, which must already
be declared (``python -m research.registry declare SPEC``) with the same config hash, so a run
cannot drift from what was declared. (``paperpilot.intraday``'s own CLI gives every flag a
default, so it cannot tell a flag that was passed from one left alone; this runner has none.)

Before scoring, the runner checks that the checkout is clean, that the code a result depends
on is unchanged since the declaration, and that the data's hash matches the spec's declared
``data.manifest_sha256`` (``python -m research.registry manifest SPEC`` prints it). The data
is hashed again after scoring. A run
that can't meet these checks is refused, unless ``--exploratory REASON`` is given, which marks
the line exploratory: it can inform, never decide.
"""

from __future__ import annotations

import argparse
import subprocess  # nosec B404
import sys
from datetime import date, time
from pathlib import Path

from paperpilot.exchange_calendar import sessions_between
from paperpilot.intraday.backtest import BENCHMARK, Costs, trading_dates
from paperpilot.intraday.bars import BarError, load_dir
from paperpilot.intraday.strategy import RuleConfig, ScanConfig

from research import measurement as ms
from research import registry as reg

ROOT = Path(__file__).resolve().parent.parent
# A result depends on these; a change between declaration and run makes the run exploratory.
CODE_PATHS = ("paperpilot", "research/measurement.py", "research/run_experiment.py", "research/registry.py")
BOOTSTRAP_DRAWS = 10_000
BOOTSTRAP_SEED = 27


def window_dates(dates: list[date], start: date, end: date, lookback: int, extra_closures=()) -> list[date]:
    """The exchange sessions in [start, end], after checking the data reaches both ends.

    Sessions missing inside the window are not dropped: #44's coverage mask marks them unknown,
    and an unknown session nulls every whole-window figure.
    """
    expected = sessions_between(start, end, extra_closures)
    if not expected:
        raise reg.SpecError(f"no exchange sessions between {start} and {end}")
    before = sum(d < start for d in dates)
    if before < lookback:
        raise reg.SpecError(f"the data has {before} sessions before {start}; the scanner needs {lookback}")
    if not dates or dates[-1] < expected[-1]:
        raise reg.SpecError(f"the data ends before the window's last session {expected[-1]}")
    return expected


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


def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,  # nosec B603 B607
                             timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def code_problems(declared_commit: str | None) -> tuple[str | None, list[str]]:
    """The checked-out commit, and why this checkout can't produce a confirmatory result."""
    head = (_git("rev-parse", "HEAD") or "").strip() or None
    if head is None:
        return None, ["git is unavailable, so the code can't be tied to the declaration"]
    problems = []
    dirty = _git("status", "--porcelain", "--", *CODE_PATHS)
    if dirty is None or dirty.strip():
        problems.append("uncommitted changes in the code a result depends on")
    if not declared_commit:
        problems.append("the declaration has no commit")
    elif declared_commit != head:
        changed = _git("diff", "--name-only", declared_commit, head, "--", *CODE_PATHS)
        if changed is None:
            problems.append(f"declared commit {declared_commit[:12]} is not in this checkout")
        elif changed.strip():
            problems.append("code changed since the declaration: " + ", ".join(changed.split()))
    return head, problems


def overlaps(a_start: str, a_end: str, b_start: date, b_end: date) -> bool:
    return date.fromisoformat(a_start) <= b_end and b_start <= date.fromisoformat(a_end)


def run(spec_path: str | Path, window: str, *, data_dir: str | Path | None = None,
        override_reason: str | None = None, exploratory_reason: str | None = None,
        registry_path: str | Path = reg.REGISTRY_PATH, draws: int = BOOTSTRAP_DRAWS,
        code_check=code_problems) -> dict:
    spec = reg.load_spec(spec_path)
    lines = reg.read_registry(registry_path)
    decl = reg.declaration(lines, spec["id"])
    if decl is None:
        raise reg.SpecError(f"{spec['id']} is not declared; run `python -m research.registry declare` first")
    digest = reg.config_sha256(spec)
    if decl["config_sha256"] != digest:
        raise reg.SpecError(f"{spec['id']}: spec no longer matches its declaration "
                            f"({digest[:12]} vs {decl['config_sha256'][:12]}); a changed spec needs a new id")
    cfg = spec["config"]
    if cfg["early_exit"]:
        raise reg.SpecError("early_exit specs can't be scored yet: #44's measurement layer has no early-exit replay")
    windows = reg.check_windows(spec["windows"])
    if window not in windows:
        raise reg.SpecError(f"{spec['id']} declares no {window} window")
    start, end = windows[window]
    previous = [ln for ln in lines if ln["kind"] == "run" and ln["id"] == spec["id"]]
    last_look = window == "last_look"
    if last_look:
        done = [ln for ln in previous if ln["last_look"]]
        if done and not override_reason:
            raise reg.SpecError(f"{spec['id']} already had its last look ({done[0]['run_at']}); "
                                "a second one needs --override-last-look REASON, which is logged")
    elif override_reason:
        raise reg.SpecError("--override-last-look only applies to the last_look window")

    commit, reasons = code_check(decl["commit"])
    built = build(spec)
    watch = reg.spec_symbols(spec)
    directory = Path(data_dir) if data_dir else ROOT / spec["data"]["dir"]
    try:
        manifest = reg.data_manifest_sha256(directory, watch)
        universe = load_dir(directory, watch, built["extra"])
    except (OSError, BarError) as exc:
        raise reg.SpecError(f"cannot load the spec's data: {exc}") from None
    if any(v.synthetic for v in universe.values()):
        raise reg.SpecError("synthetic bars cannot be registered as an experiment result")
    declared_manifest = spec["data"]["manifest_sha256"]
    if declared_manifest is None:
        reasons.append("the spec declares no data manifest")
    elif declared_manifest != manifest:
        reasons.append("data differs from the spec's declared manifest")
    if reasons and not exploratory_reason:
        raise reg.SpecError("refused, because " + "; ".join(reasons) +
                            ". Fix it, or rerun with --exploratory REASON to log an exploratory line")
    if override_reason:
        reasons.append("second last look: " + override_reason)

    window_dates(trading_dates(universe), start, end, cfg["scan"]["lookback"], built["extra"])
    try:
        plans = ms.build_plans(universe, start, end, built["rule"], built["scan"], extra_closures=built["extra"])
    except ValueError as exc:
        raise reg.SpecError(str(exc)) from None
    mode = "combined" if cfg["fallback"] else "strict"
    metrics = {}
    for label, costs in (("base", built["costs"]), ("2x", built["costs"].scaled(cfg["stress_factor"]))):
        rows = ms.replay(universe, plans, mode=mode, rule=built["rule"], costs=costs, capital=cfg["capital"],
                         loss_limit=cfg["loss_limit"], whole_shares=cfg["whole_shares"])
        metrics[label] = ms.summary(rows) | {
            "trade_r_week_ci": ms.trade_r_interval(rows, seed=BOOTSTRAP_SEED, draws=draws)}
    if reg.data_manifest_sha256(directory, watch) != manifest:
        raise reg.SpecError("the data files changed while the run was scoring; nothing was logged")

    stressed = metrics["2x"]
    line = {
        "kind": "run", "id": spec["id"], "run_at": reg.utc_now(), "commit": commit,
        "config_sha256": digest, "data_manifest_sha256": manifest, "data_dir_overridden": data_dir is not None,
        "window": window, "window_start": str(start), "window_end": str(end), "last_look": last_look,
        "last_look_prior_uses": sum(1 for ln in lines if ln["kind"] == "run" and ln["last_look"]
                                    and overlaps(ln["window_start"], ln["window_end"], start, end)),
        "override_reason": override_reason,
        "exploratory": bool(reasons) or exploratory_reason is not None,
        "exploratory_reason": "; ".join(([exploratory_reason] if exploratory_reason else []) + reasons) or None,
        "account": mode, "sessions": stressed["sessions"], "unknown_sessions": stressed["unknown_sessions"],
        "trades": stressed["trades"],
        "r_per_session": stressed["r_per_session"], "trade_r_mean": stressed["trade_r_mean"],
        "trade_r_ci95": stressed["trade_r_week_ci"]["ci95"],
        "sharpe": stressed["annualized_sharpe_zero_rf"],
        "return_base": metrics["base"]["return"], "return_stressed": stressed["return"],
        "max_drawdown_stressed": stressed["max_drawdown"],
        "metrics": metrics, "decision": "pending",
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
                   help="allow a second last-look run; logged, and the line is exploratory")
    p.add_argument("--exploratory", metavar="REASON",
                   help="log the run even if a freeze check fails; the line is marked exploratory")
    args = p.parse_args(argv)
    try:
        line = run(args.spec, args.window, data_dir=args.data_dir, override_reason=args.override_last_look,
                   exploratory_reason=args.exploratory)
    except reg.SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rps = line["r_per_session"]
    shown = "unavailable (unknown sessions)" if rps is None else f"{rps:+.3f}"
    print(f"{line['id']} {line['window']} {line['window_start']}..{line['window_end']}: {line['sessions']} sessions "
          f"({line['unknown_sessions']} unknown), {line['trades']} trades, R/session at 2x costs {shown}. "
          "Logged as pending" + (", exploratory." if line["exploratory"] else "."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
