"""Offline measurement harness for intraday ORB research (#44).

No broker imports, no network, no runtime configuration. The reference fill
model is the existing backtest, NOT a validated live-fill model (#28).
"""
from __future__ import annotations

import hashlib
import math
import random
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from statistics import mean, stdev

from paperpilot.exchange_calendar import REGULAR_OPEN, session_close, sessions_between
from paperpilot.intraday.backtest import Costs, run_buy_and_hold, simulate_trade
from paperpilot.intraday.bars import SymbolData, at
from paperpilot.intraday.strategy import (
    RuleConfig, ScanConfig, candidates, fallback_scan, find_entry,
)


@dataclass(frozen=True)
class Plan:
    day: date
    strict: tuple[str, ...]
    eligible: tuple[str, ...]
    unknown: bool = False


@dataclass(frozen=True)
class Session:
    day: date
    status: str  # missing, no_pick, no_signal, size_refused, filled
    symbol: str | None
    equity_before: float
    pnl: float | None
    planned_loss: float | None = None
    minutes: float | None = None
    fees: float = 0.0
    slippage: float = 0.0
    pick_type: str | None = None
    exit_reason: str | None = None
    entry: float | None = None
    stop: float | None = None
    shares: float | None = None
    entry_minute: str | None = None
    exit_minute: str | None = None

    @property
    def r(self) -> float | None:
        if self.pnl is None:
            return None
        if self.status != "filled":
            return 0.0
        return self.pnl / self.planned_loss if self.planned_loss and self.planned_loss > 0 else None

    @property
    def session_return(self) -> float | None:
        return self.pnl / self.equity_before if self.pnl is not None and self.equity_before > 0 else None


def full_session(data: SymbolData, day: date) -> bool:
    """Conservative reference coverage, not a claim that each IEX minute must trade."""
    bars = data.days.get(day, [])
    start, end = at(day, REGULAR_OPEN), at(day, session_close(day))
    count = int((end - start).total_seconds() / 60)
    return len(bars) == count and all(
        bar.ts == start + timedelta(minutes=i) and
        all(math.isfinite(x) for x in (bar.open, bar.high, bar.low, bar.close, bar.volume))
        for i, bar in enumerate(bars)
    )


def build_plans(universe: dict[str, SymbolData], start: date, end: date,
                rule: RuleConfig, scan: ScanConfig, *, extra_closures=()) -> list[Plan]:
    """Freeze scan-time choices. Missing coverage censors the entire comparison,
    never changes which name is picked. Strict full-minute coverage is an
    intentionally conservative first policy pending #28/#45.
    """
    if "SPY" not in universe or start > end or scan.lookback < 1:
        raise ValueError("SPY, an ordered window and positive lookback required")
    dates = sessions_between(start, end, extra_closures)
    if not dates:
        raise ValueError("no sessions in window")
    history = sessions_between(start - timedelta(days=scan.lookback * 4 + 30),
                               end, extra_closures)
    complete = {d: all(full_session(data, d) for data in universe.values()) for d in history}
    plans = []
    for d in dates:
        pos = history.index(d)
        prior = history[max(0, pos - scan.lookback):pos]
        if len(prior) < scan.lookback or not all(complete[x] for x in prior + [d]):
            plans.append(Plan(d, (), (), True))
            continue
        strict = tuple(c.symbol for c in candidates(universe, d, rule, scan))
        eligible = tuple(c.symbol for c in candidates(universe, d, rule, fallback_scan(scan)))
        plans.append(Plan(d, strict, eligible))
    return plans


def choose(plan: Plan, mode: str, seed: int = 0, fixed: str = "SPY") -> str | None:
    if plan.unknown:
        return None
    if mode == "strict":
        pool = plan.strict
    elif mode == "combined":
        pool = plan.strict or plan.eligible
    elif mode == "fixed":
        return fixed
    elif mode == "fixed_on_strict":
        return fixed if plan.strict else None
    elif mode in ("random_strict", "random_eligible", "random_eligible_on_strict"):
        pool = plan.strict if mode == "random_strict" else plan.eligible
        if mode == "random_eligible_on_strict" and not plan.strict:
            return None
        # A date-keyed deterministic draw avoids seed drift on missing days.
        return random.Random(f"{seed}:{plan.day.isoformat()}").choice(sorted(pool)) if pool else None
    else:
        raise ValueError(f"unknown mode: {mode}")
    return pool[0] if pool else None


def planned_loss(entry: float, stop: float, shares: float, costs: Costs) -> float:
    """Reference sizing denominator: entry already includes buy slippage;
    stop includes modeled sell slippage, plus both fill fees. Gaps may exceed it.
    """
    stop_fill = max(stop - costs.slippage, 0.0)
    return shares * (entry - stop_fill) + costs.fee(shares * entry) + costs.fee(shares * stop_fill)


def replay(universe: dict[str, SymbolData], plans: list[Plan], *, mode: str,
           rule: RuleConfig, costs: Costs, capital: float, loss_limit: float,
           seed: int = 0, fixed: str = "SPY", whole_shares: bool = False) -> list[Session]:
    """One simulation per account, flat every session; prior proceeds settle T+1.
    Unknown days carry forward modeled cash only for conditional observed-day
    statistics. They never constitute evidence of a zero realized return.
    """
    if (not all(math.isfinite(v) for v in (capital, loss_limit, costs.bps, costs.slippage,
                                           costs.commission)) or
            capital <= 0 or loss_limit <= 0 or min(costs.bps, costs.slippage, costs.commission) < 0):
        raise ValueError("positive finite capital/risk and nonnegative finite costs required")
    if not plans or [p.day for p in plans] != sorted({p.day for p in plans}):
        raise ValueError("plans must contain unique ordered sessions")
    if fixed not in universe:
        raise ValueError("fixed control not in universe")
    cash = capital
    rows = []
    for p in plans:
        symbol = choose(p, mode, seed, fixed)
        if p.unknown:
            rows.append(Session(p.day, "missing", None, cash, None))
            continue
        if symbol is None:
            rows.append(Session(p.day, "no_pick", None, cash, 0.0, minutes=0.0))
            continue
        bars = universe[symbol].days.get(p.day)
        if not bars:
            rows.append(Session(p.day, "missing", symbol, cash, None))
            continue
        sig = find_entry(symbol, bars, p.day, rule)
        if sig is None:
            rows.append(Session(p.day, "no_signal", symbol, cash, 0.0, minutes=0.0))
            continue
        trade = simulate_trade(sig, bars, rule, cash, loss_limit, costs, whole_shares)
        if trade is None:
            rows.append(Session(p.day, "size_refused", symbol, cash, 0.0, minutes=0.0))
            continue
        risk = planned_loss(trade.entry_price, trade.stop, trade.shares, costs)
        # Minute-bar time is a lower resolution estimate: same-bar fills/exit
        # count as one minute, not a claim concerning intrabar time.
        minutes = max(1.0, (trade.exit_ts - trade.entry_ts).total_seconds() / 60)
        kind = ("strict" if symbol in p.strict else "eligible_only")
        rows.append(Session(p.day, "filled", symbol, cash, trade.pnl, risk, minutes,
                            trade.fees, trade.slippage_cost, kind, trade.reason,
                            trade.entry_price, trade.stop, trade.shares,
                            trade.entry_ts.isoformat(), trade.exit_ts.isoformat()))
        cash += trade.pnl
    return rows


def quantile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    x = p * (len(ordered) - 1)
    k = int(x)
    return ordered[k] + (ordered[min(k + 1, len(ordered) - 1)] - ordered[k]) * (x - k)


def summary(rows: list[Session]) -> dict:
    known = [r for r in rows if r.pnl is not None]
    filled = [r for r in known if r.status == "filled"]
    pnl = sum(r.pnl for r in known)
    capital = rows[0].equity_before
    equity, peak, dd = capital, capital, 0.0
    for r in known:
        equity += r.pnl
        peak = max(peak, equity)
        dd = max(dd, (peak - equity) / peak)
    rs = [r.r for r in filled if r.r is not None]
    r_sessions = [r.r for r in known if r.r is not None]
    returns = [r.session_return for r in known if r.session_return is not None]
    complete = len(known) == len(rows)
    picks = sum(r.symbol is not None and r.pnl is not None for r in rows)
    return {
        "sessions": len(rows), "known_sessions": len(known), "unknown_sessions": len(rows)-len(known),
        "conditional_observed_only": not complete,
        "statuses": {s: sum(r.status == s for r in rows) for s in
                     ("missing", "no_pick", "no_signal", "size_refused", "filled")},
        "picks": picks, "trades": len(filled),
        "fill_rate_per_pick": len(filled)/picks if picks else None,
        "trade_rate_known": len(filled)/len(known) if known else None,
        "skip_rate_known": 1-len(filled)/len(known) if known else None,
        "net_pnl": pnl if complete else None,
        "return": pnl/capital if complete else None,
        "max_drawdown": dd if complete else None,
        "observed_only_pnl": pnl if known else None,
        "observed_only_return": pnl/capital if known else None,
        "observed_only_drawdown": dd if known else None,
        "trade_r_mean": mean(rs) if rs else None,
        "trade_r_total": sum(rs) if rs else None,
        "defined_trade_r": len(rs),
        "r_per_session": mean(r_sessions) if complete and len(r_sessions)==len(rows) else None,
        "observed_only_r_per_session": mean(r_sessions) if r_sessions else None,
        "planned_loss_median": quantile([r.planned_loss for r in filled if r.planned_loss is not None], .5),
        "worst_trade": min((r.pnl for r in filled), default=None),
        "worst_day": min((r.pnl for r in known), default=None),
        "win_rate": sum(r.pnl > 0 for r in filled)/len(filled) if filled else None,
        "minutes_in_market": sum(r.minutes for r in filled) if known else None,
        "fees": sum(r.fees for r in filled), "modeled_slippage": sum(r.slippage for r in filled),
        "gross_turnover_notional": sum(2*r.entry*r.shares + r.pnl + r.fees for r in filled),
        "annualized_sharpe_zero_rf": (mean(returns)/stdev(returns)*math.sqrt(252)
                                      if complete and len(returns)==len(rows) and len(returns)>1
                                      and stdev(returns)>0 else None),
        "by_pick_type": {k: {"trades": sum(r.pick_type==k for r in filled),
                             "pnl": sum(r.pnl for r in filled if r.pick_type==k)}
                         for k in ("strict", "eligible_only")},
    }


def paired(a: list[Session], b: list[Session], *, seed: int, draws: int,
           duration_tolerance: float | None = None, metric: str = "session_return") -> dict:
    """Paired calendar-week cluster bootstrap of mean session differences.
    Missing/undefined pairs are excluded and counted. Exposure matched subsets
    are retrospective descriptions, never an executable signal or causal claim.
    """
    if not 1 <= draws <= 100_000 or metric not in ("session_return", "r", "pnl"):
        raise ValueError("invalid bootstrap configuration")
    if duration_tolerance is not None and (not math.isfinite(duration_tolerance) or duration_tolerance < 0):
        raise ValueError("duration tolerance must be finite and nonnegative")
    if [r.day for r in a] != [r.day for r in b] or len({r.day for r in a}) != len(a):
        raise ValueError("paired accounts require identical unique sessions")
    blocks = {}
    missing = unmatched = 0
    for x, y in zip(a, b):
        u, v = getattr(x, metric), getattr(y, metric)
        if u is None or v is None:
            missing += 1
            continue
        if duration_tolerance is not None and (
            x.status != "filled" or y.status != "filled" or
            abs(x.minutes - y.minutes) > duration_tolerance
        ):
            unmatched += 1
            continue
        iso = x.day.isocalendar()
        blocks.setdefault((iso.year, iso.week), []).append(u-v)
    groups = [blocks[k] for k in sorted(blocks)]
    flat = [v for group in groups for v in group]
    rng = random.Random(seed)
    boot = []
    if len(groups) >= 2:
        totals = [(sum(g),len(g)) for g in groups]
        for _ in range(draws):
            sample = [rng.choice(totals) for _ in totals]
            boot.append(sum(g[0] for g in sample)/sum(g[1] for g in sample))
    return {"metric": metric, "mean_difference": mean(flat) if flat else None,
            "paired_sessions": len(flat), "missing_pairs": missing,
            "unmatched_exposure": unmatched, "weeks": len(groups),
            "seed": seed, "draws": draws, "ci95": [quantile(boot,.025), quantile(boot,.975)] if boot else None,
            "duration_tolerance_minutes": duration_tolerance}


def trade_r_interval(rows: list[Session], *, seed: int, draws: int) -> dict:
    """Conditional on reconciled trades; preserve weeks as clusters."""
    from dataclasses import replace
    filled = [r for r in rows if r.status == "filled"]
    zero = [replace(r,pnl=0.0) for r in filled]
    result = paired(filled,zero,seed=seed,draws=draws,metric="r")
    result["unknown_sessions_outside_trade_sample"] = sum(r.pnl is None for r in rows)
    return result


def spy_same_minutes(rows: list[Session], spy: SymbolData, costs: Costs) -> dict:
    """Retrospective same-minutes, equal-entry-notional SPY exposure control.
    Uses both minute opens, not unknowable intrabar exit prices. Not a live
    signal, and not an independent compounded strategy or a total-return fund.
    """
    pairs, missing = [], 0
    for r in rows:
        if r.status != "filled":
            continue
        bars = {b.ts.isoformat():b for b in spy.days.get(r.day,[])}
        buy, sell = bars.get(r.entry_minute), bars.get(r.exit_minute)
        if buy is None or sell is None or r.entry is None or r.shares is None:
            missing += 1
            continue
        entry, exit_px = buy.open+costs.slippage, max(sell.open-costs.slippage,.01)
        notional = r.entry*r.shares
        shares = notional/entry
        spy_pnl = shares*(exit_px-entry)-costs.fee(notional)-costs.fee(shares*exit_px)
        pairs.append((r.pnl,spy_pnl,notional,notional*r.minutes/60))
    hours = sum(p[3] for p in pairs)
    return {"matched_trades":len(pairs),"missing_matches":missing,
            "strategy_net_pnl":sum(p[0] for p in pairs) if pairs else None,
            "spy_net_pnl":sum(p[1] for p in pairs) if pairs else None,
            "strategy_return_per_dollar_hour":sum(p[0] for p in pairs)/hours if hours else None,
            "spy_return_per_dollar_hour":sum(p[1] for p in pairs)/hours if hours else None,
            "method":"equal entry notional; SPY minute opens; both fees and slippage; ex-post matched exposure"}


def report(universe: dict[str, SymbolData], plans: list[Plan], *, rule: RuleConfig,
           costs: Costs, capital: float, loss_limit: float, seeds: tuple[int, ...],
           bootstrap_seed: int, draws: int, duration_tolerance: float,
           fixed: str = "SPY", whole_shares: bool = False,
           spy_total_returns: dict[date, float] | None = None) -> dict:
    """Compare all predeclared seeds and base/2x costs. SPY daily total returns
    are optional externally supplied close-to-close context (gross dividends
    reinvested, no trade costs), not the same first-open/last-close benchmark.
    """
    if not seeds or len(set(seeds)) != len(seeds) or any(type(s) is not int for s in seeds):
        raise ValueError("predeclare nonempty unique random seeds")
    dates = [p.day for p in plans]
    out = {"scenarios": {}, "random_seeds": list(seeds), "bootstrap_seed": bootstrap_seed,
           "bootstrap_draws": draws, "duration_tolerance_minutes": duration_tolerance,
           "coverage_policy": "full minute bars all symbols and preceding lookback; common unknown mask",
           "fill_model": "reference next-available-bar simulation; live parity unverified",
           "cash_return": 0.0, "spy_total_return_context": None,
           "spy_total_return_assumption": "supplied close-to-close returns with dividends reinvested; gross, no costs"}
    if spy_total_returns is not None:
        if all(d in spy_total_returns and math.isfinite(spy_total_returns[d]) and
               spy_total_returns[d] >= -1 for d in dates):
            out["spy_total_return_context"] = math.prod(1+spy_total_returns[d] for d in dates)-1
    for label, c in (("base",costs),("2x",costs.scaled(2))):
        kw = dict(rule=rule, costs=c, capital=capital, loss_limit=loss_limit,
                  fixed=fixed, whole_shares=whole_shares)
        accounts = {m: replay(universe,plans,mode=m,**kw)
                    for m in ("strict","combined","fixed","fixed_on_strict")}
        for m in ("random_strict","random_eligible","random_eligible_on_strict"):
            for seed in seeds:
                accounts[f"{m}:{seed}"] = replay(universe,plans,mode=m,seed=seed,**kw)
        metrics = {k:summary(v) | {"trade_r_week_ci":trade_r_interval(v,seed=bootstrap_seed,draws=draws)}
                   for k,v in accounts.items()}
        random_distribution = {}
        for mode in ("random_strict","random_eligible","random_eligible_on_strict"):
            vals = [metrics[f"{mode}:{seed}"]["return"] for seed in seeds]
            vals = [v for v in vals if v is not None]
            random_distribution[mode] = {"complete_accounts":len(vals),
                                         "p10":quantile(vals,.1),"median":quantile(vals,.5),"p90":quantile(vals,.9),
                                         "p95":quantile(vals,.95),
                                         "r_per_session_p95":quantile([metrics[f"{mode}:{seed}"]["r_per_session"] for seed in seeds
                                                                        if metrics[f"{mode}:{seed}"]["r_per_session"] is not None],.95)}
        pairs = {}
        for name, rows in accounts.items():
            if name=="strict":
                continue
            baselines = ("combined",) if name.startswith("random_eligible:") else ("strict",)
            if name == "fixed":
                baselines = ("strict","combined")
            for baseline in baselines:
                comparisons = {}
                for metric in ("session_return","r","pnl"):
                    comparisons[metric] = paired(accounts[baseline],rows,seed=bootstrap_seed,draws=draws,metric=metric)
                comparisons["exposure_matched_return"] = paired(
                    accounts[baseline],rows,seed=bootstrap_seed,draws=draws,duration_tolerance=duration_tolerance)
                pairs[f"{baseline} minus {name}"] = comparisons
        spy = None
        if all(full_session(universe["SPY"],d) for d in dates):
            bh = run_buy_and_hold(universe["SPY"],dates,capital=capital,costs=c)
            spy = {"return":bh.net_return,"max_drawdown":bh.max_drawdown,"dividends":"excluded"}
        out["scenarios"][label] = {"metrics":metrics,"pairs":pairs,
                                   "random_return_distribution":random_distribution,"spy_price_only":spy,
                                   "spy_same_minutes":{k:spy_same_minutes(v,universe["SPY"],c)
                                                       for k,v in accounts.items()},
                                   "ledger":{k:[asdict(r)|{"day":r.day.isoformat(),"r":r.r}
                                                for r in v] for k,v in accounts.items()}}
    return out

def canonical_hash(value: object) -> str:
    """Canonical JSON digest for replay inputs; rejects NaN and infinities."""
    import json
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",",":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def main(argv=None) -> int:
    import argparse
    import json
    from datetime import time
    from pathlib import Path

    from paperpilot.intraday.bars import load_dir
    from paperpilot.intraday.synthetic import synthetic_universe

    p = argparse.ArgumentParser(description="Offline #44 measurement report; no broker access")
    p.add_argument("spec", type=Path, help="frozen JSON specification (see research/measurement.md)")
    p.add_argument("--data", type=Path, help="private minute data directory, never committed")
    p.add_argument("--synthetic", action="store_true")
    p.add_argument("--spy-total-returns", type=Path, help="optional JSON date -> dividend-inclusive close-to-close return")
    p.add_argument("--sizing-audit", action="store_true", help="run the frozen #30 risk/cash grid")
    p.add_argument("--gap-shock-per-share", type=float, default=None, help="explicit additional adverse dollars/share on stop exits; required for sizing audit")
    args = p.parse_args(argv)
    if args.sizing_audit != (args.gap_shock_per_share is not None):
        p.error("sizing-audit requires explicit gap-shock-per-share; do not pass it in measurement mode")
    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    required = {"commit","feed","window_start","window_end","watchlist","rule","scan","costs",
                "capital","loss_limit","seeds","bootstrap_seed","draws","duration_tolerance",
                "trial_family","whole_shares","fixed_symbol","data_manifest_sha256"}
    if set(spec) != required:
        p.error("spec must include exactly the documented keys")
    start,end = date.fromisoformat(spec["window_start"]),date.fromisoformat(spec["window_end"])
    rule_args = dict(spec["rule"])
    if "last_entry" in rule_args:
        rule_args["last_entry"] = time.fromisoformat(rule_args["last_entry"])
    rule,scan,costs = RuleConfig(**rule_args),ScanConfig(**spec["scan"]),Costs(**spec["costs"])
    watch = spec["watchlist"]
    if (len(set(watch)) != len(watch) or "SPY" not in watch or
        any(not s or not all(c.isupper() or c.isdigit() or c in ".-" for c in s) for s in watch)):
        p.error("watchlist must contain unique uppercase symbol names and SPY")
    if not spec["trial_family"] or not isinstance(spec["trial_family"],list):
        p.error("declare a finite nonempty trial family")
    if args.synthetic:
        if spec["feed"] != "synthetic" or args.data:
            p.error("synthetic mode requires synthetic feed and no real data")
        universe = synthetic_universe(start-timedelta(days=scan.lookback*4+30),end,
                                       {s:100.0 for s in watch})
        manifest = canonical_hash({"synthetic":True,"start":str(start),"end":str(end),
                                   "lookback":scan.lookback,"watchlist":watch})
    else:
        if args.data is None or spec["feed"] == "synthetic":
            p.error("provide private minute data and its real feed")
        # Verify the declared revision before reading real inputs. This does not
        # replace the registry\u2019s clean-checkout and preregistration requirements.
        import subprocess
        revision = subprocess.run(["git","rev-parse","HEAD"], check=True,
                                  capture_output=True,text=True).stdout.strip()
        if revision != spec["commit"]:
            p.error("checkout revision differs from frozen spec")
        def digest(path):
            with path.open("rb") as f:
                h=hashlib.sha256()
                for chunk in iter(lambda:f.read(1024*1024),b""):
                    h.update(chunk)
                return h.hexdigest()
        manifest = canonical_hash({s:digest(args.data/f"{s}.csv") for s in sorted(watch)})
        if manifest != spec["data_manifest_sha256"]:
            p.error("data manifest mismatch; freeze the actual input first")
        universe = load_dir(args.data,watch)
        if any(v.synthetic for v in universe.values()):
            p.error("synthetic-labelled file in real-data run")
    if args.synthetic and spec["data_manifest_sha256"] not in (None,manifest):
        p.error("synthetic data manifest mismatch")
    total = (None if args.spy_total_returns is None else
             {date.fromisoformat(k):float(v) for k,v in json.loads(
                 args.spy_total_returns.read_text(encoding="utf-8")).items()})
    plans = build_plans(universe,start,end,rule,scan)
    if args.sizing_audit:
        from research.sizing_audit import audit
        result = audit(universe,plans,rule,costs,seed=spec["bootstrap_seed"],draws=spec["draws"],
                       gap_shock_per_share=args.gap_shock_per_share,whole_shares=spec["whole_shares"])
    else:
        result = report(universe,plans,rule=rule,costs=costs,capital=spec["capital"],
                    loss_limit=spec["loss_limit"],seeds=tuple(spec["seeds"]),
                    bootstrap_seed=spec["bootstrap_seed"],draws=spec["draws"],
                    duration_tolerance=spec["duration_tolerance"],fixed=spec["fixed_symbol"],
                    whole_shares=spec["whole_shares"],spy_total_returns=total)
    result["metadata"] = {"spec":spec,"config_sha256":canonical_hash(spec),
                          "declared_trial_count":len(spec["trial_family"]),
                          "account_cost_lanes":(len(result["lanes"]) if args.sizing_audit else
                                               sum(len(s["metrics"]) for s in result["scenarios"].values())),
                          "sizing_audit":args.sizing_audit, "gap_shock_per_share":args.gap_shock_per_share,
                          "run_config_sha256":canonical_hash({"spec":spec,"sizing_audit":args.sizing_audit,
                                                              "gap_shock_per_share":args.gap_shock_per_share}),
                          "data_manifest_sha256":manifest,
                          "spy_total_returns_sha256":None if total is None else
                          canonical_hash({d.isoformat():v for d,v in total.items()}),
                          "synthetic":args.synthetic,
                          "status":"exploratory/reference only; no promotion decision"}
    print(json.dumps(result,indent=2,allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
