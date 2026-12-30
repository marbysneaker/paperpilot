"""Offline #30 sizing audit. Uses frozen reference ORB signals and exits;
does not alter any worker, account, risk limit, or order.
"""
from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass
from datetime import date
from statistics import mean

from paperpilot.intraday.backtest import Costs, MIN_NOTIONAL, simulate_trade, size_position
from paperpilot.intraday.bars import SymbolData
from paperpilot.intraday.strategy import RuleConfig, find_entry
from research.measurement import Plan, choose, planned_loss, quantile


LANES = ((500.,2.5),(500.,5.),(500.,10.),(500.,12.5),(500.,25.),
         (500.,35.),(500.,50.),(2000.,50.))


@dataclass(frozen=True)
class Opportunity:
    day: date
    status: str  # missing, no_pick, no_signal, invalid_entry, signal
    symbol: str | None = None
    entry: float | None = None
    stop: float | None = None
    exit: float | None = None
    reason: str | None = None
    pick_type: str | None = None


@dataclass(frozen=True)
class AuditRow:
    day: date
    status: str
    symbol: str | None
    equity_before: float
    risk_cap: float
    entry: float | None = None
    stop: float | None = None
    exit: float | None = None
    risk_qty: float | None = None
    cash_qty: float | None = None
    quantity: float | None = None
    bound: str | None = None
    rounding_removed: float | None = None
    planned: float | None = None
    planned_pct: float | None = None
    pnl: float | None = None
    realized_r: float | None = None
    reason: str | None = None
    pick_type: str | None = None
    fees: float | None = None


def freeze(universe: dict[str,SymbolData], plans: list[Plan], mode: str, rule: RuleConfig,
           costs: Costs) -> list[Opportunity]:
    """Entry/exit prices independent of capital in the existing reference
    fill model. Cost lane may alter fills/targets; risk scenarios never do.
    """
    if mode not in ("strict","combined"):
        raise ValueError("strict or combined only")
    rows=[]
    for p in plans:
        sym=choose(p,mode)
        if p.unknown:
            rows.append(Opportunity(p.day,"missing"))
            continue
        if sym is None:
            rows.append(Opportunity(p.day,"no_pick"))
            continue
        bars=universe[sym].days.get(p.day)
        if not bars:
            rows.append(Opportunity(p.day,"missing",sym))
            continue
        sig=find_entry(sym,bars,p.day,rule)
        if sig is None:
            rows.append(Opportunity(p.day,"no_signal",sym))
            continue
        entry=bars[sig.fill_index].open+costs.slippage
        kind="strict" if sym in p.strict else "eligible_only"
        if entry<=sig.or_low:
            rows.append(Opportunity(p.day,"invalid_entry",sym,entry,sig.or_low,pick_type=kind))
            continue
        # Sufficient artificial capacity to obtain the per-share fill/exit
        # template only. Actual quantities always use the declared account.
        ample=max(1.,entry)*10*(1+costs.bps/10000)+costs.commission*3
        t=simulate_trade(sig,bars,rule,ample,ample,costs)
        if t is None:
            raise ValueError("could not produce valid reference fill template")
        rows.append(Opportunity(p.day,"signal",sym,t.entry_price,t.stop,t.exit_price,t.reason,kind))
    return rows


def size_one(op: Opportunity, equity: float, cap: float, costs: Costs, *,
             whole_shares: bool=False, gap_shock_per_share: float=0.) -> AuditRow:
    """Exactly the reference cash/risk limits, with reason and quantity audit."""
    if op.status=="missing":
        return AuditRow(op.day,"missing",op.symbol,equity,cap,pnl=None)
    if op.status!="signal":
        return AuditRow(op.day,op.status,op.symbol,equity,cap,entry=op.entry,stop=op.stop,
                        pnl=0.,pick_type=op.pick_type)
    entry,stop=op.entry,op.stop
    stop_fill=max(stop-costs.slippage,0.)
    risk_per_share=entry-stop_fill+(entry+stop_fill)*costs.bps/10000
    rq=max(0.,cap-2*costs.commission)/risk_per_share
    cq=max(0.,equity-costs.commission)/(entry*(1+costs.bps/10000))
    if math.isclose(rq,cq,rel_tol=1e-10,abs_tol=1e-12):
        bound="tie"
    else:
        bound="risk" if rq<cq else "cash"
    raw=min(rq,cq)
    rounded=math.floor(raw) if whole_shares else raw
    refused=rounded*entry<MIN_NOTIONAL or equity<=0
    qty=size_position(entry,stop,equity,cap,costs,whole_shares)
    if refused or qty<=0:
        return AuditRow(op.day,"size_refused",op.symbol,equity,cap,entry,stop,op.exit,
                        rq,cq,0.,bound,raw-rounded,pnl=0.,pick_type=op.pick_type)
    # Stress an *additional* adverse gap on stop exits, never re-size after
    # seeing it. Recompute actual exit fees, without changing the denominator.
    exit_px=max(.01,op.exit-gap_shock_per_share) if op.reason=="stop" else op.exit
    planned=planned_loss(entry,stop,qty,costs)
    fees=costs.fee(qty*entry)+costs.fee(qty*exit_px)
    pnl=qty*(exit_px-entry)-fees
    return AuditRow(op.day,"filled",op.symbol,equity,cap,entry,stop,exit_px,rq,cq,qty,bound,
                    raw-rounded,planned,planned/equity,pnl,pnl/planned if planned>0 else None,
                    op.reason,op.pick_type,fees)


def replay_sizing(ops: list[Opportunity], capital: float, cap: float, costs: Costs, *,
                  whole_shares: bool=False,gap_shock_per_share: float=0.) -> list[AuditRow]:
    if (capital<=0 or cap<=0 or min(costs.bps,costs.slippage,costs.commission,gap_shock_per_share)<0 or
        not all(math.isfinite(x) for x in (capital,cap,costs.bps,costs.slippage,
                                           costs.commission,gap_shock_per_share))):
        raise ValueError("finite positive capital/cap and finite nonnegative costs/shock required")
    cash=capital
    rows=[]
    for op in ops:
        row=size_one(op,cash,cap,costs,whole_shares=whole_shares,gap_shock_per_share=gap_shock_per_share)
        rows.append(row)
        if row.pnl is not None:
            cash+=row.pnl
    return rows


def stats(rows: list[AuditRow],capital: float) -> dict:
    full=[r for r in rows if r.status=="filled"]
    signals=[r for r in rows if r.status in ("filled","size_refused")]
    known=[r for r in rows if r.pnl is not None]
    missing=len(rows)-len(known)
    cash=peak=capital
    dd=0.
    streak=longest=0
    for r in rows:
        if r.pnl is None:
            streak=0  # cannot infer a losing streak through missing evidence
            continue
        cash+=r.pnl
        peak=max(peak,cash)
        dd=max(dd,(peak-cash)/peak)
        if r.status=="filled":
            streak=streak+1 if r.pnl<0 else 0
            longest=max(longest,streak)
    def distribution(values):
        return {"p10":quantile(values,.1),"median":quantile(values,.5),"p90":quantile(values,.9)}
    return {"sessions":len(rows),"missing":missing,"fills":len(full),"signals":len(signals),
            "no_trade_known":len(known)-len(full),"size_refused":sum(r.status=="size_refused" for r in rows),
            "invalid_entry":sum(r.status=="invalid_entry" for r in rows),
            "bound_fills":{k:sum(r.bound==k for r in full) for k in ("cash","risk","tie")},
            "bound_signals":{k:sum(r.bound==k for r in signals) for k in ("cash","risk","tie")},
            "rounded_down":sum(bool(r.rounding_removed) for r in signals),
            "planned_loss":distribution([r.planned for r in full]),
            "planned_equity_fraction":distribution([r.planned_pct for r in full]),
            "entry_stop_fraction":distribution([(r.entry-r.stop)/r.entry for r in full]),
            "realized_r":distribution([r.realized_r for r in full if r.realized_r is not None]),
            "mean_realized_r":mean([r.realized_r for r in full if r.realized_r is not None])
                              if any(r.realized_r is not None for r in full) else None,
            "loss_beyond_plan":sum(r.pnl<-r.planned-1e-9 for r in full),
            "net_pnl":None if missing else cash-capital,
            "net_return":None if missing else cash/capital-1,
            "max_drawdown":None if missing else dd,
            "observed_only_pnl":cash-capital if known else None,
            "observed_only_drawdown":dd if known else None,
            "longest_observed_losing_trade_streak":longest,
            "worst_observed_day":min((r.pnl for r in known),default=None),
            "worst_observed_trade":min((r.pnl for r in full),default=None)}


def week_resamples(ops: list[Opportunity], seed: int, draws: int) -> list[list[Opportunity]]:
    """Sample intact weeks, carrying original sequence within each week.
    Never infer a loss probability from a partially observed window.
    """
    if not 1<=draws<=10_000:
        raise ValueError("draws must be in [1,10000]")
    if any(op.status=="missing" for op in ops):
        return []
    blocks={}
    for op in ops:
        i=op.day.isocalendar()
        blocks.setdefault((i.year,i.week),[]).append(op)
    weeks=[blocks[k] for k in sorted(blocks)]
    if len(weeks)<2:
        return []
    rng=random.Random(seed)
    # Same seed and opportunity weeks reused for every capital/risk lane;
    # variable-length holiday weeks cause variable sample lengths, disclosed.
    return [[op for week in (rng.choice(weeks) for _ in weeks) for op in week] for _ in range(draws)]


def stress_resamples(samples: list[list[Opportunity]],capital: float,cap: float,costs: Costs,
                     *,whole_shares: bool=False,gap_shock_per_share: float=0.) -> dict:
    """Empirical blocked-resample scenario fractions, NOT calibrated forecasts.
    Recompute size from simulated cash after each outcome; don't resample
    percentage returns of positions whose actual sizing was dollar-bounded.
    """
    thresholds=(.1,.25,.5)
    hit={str(t):0 for t in thresholds}
    end_hit={str(t):0 for t in thresholds}
    lengths=[]
    for path in samples:
        cash=capital
        low=cash
        lengths.append(len(path))
        for op in path:
            r=size_one(op,cash,cap,costs,whole_shares=whole_shares,
                       gap_shock_per_share=gap_shock_per_share)
            if r.pnl is None:
                raise ValueError("unknown in stress path")
            cash+=r.pnl
            low=min(low,cash)
        for t in thresholds:
            hit[str(t)]+=low<=capital*(1-t)
            end_hit[str(t)]+=cash<=capital*(1-t)
    n=len(samples)
    return {"draws":n,"min_path_sessions":min(lengths,default=None),
            "max_path_sessions":max(lengths,default=None),
            "fraction_ever_below_start":{k:v/n if n else None for k,v in hit.items()},
            "fraction_end_below_start":{k:v/n if n else None for k,v in end_hit.items()},
            "interpretation":"historical week-resampled stress scenarios, not real loss probabilities"}


def audit(universe: dict[str,SymbolData],plans: list[Plan],rule: RuleConfig,costs: Costs,*,
          seed: int,draws: int, gap_shock_per_share: float,whole_shares: bool=False) -> dict:
    """Frozen baseline grids, same opportunities across all sizes per cost lane.
    Additional gap shock is explicitly hypothetical; no risk parameter selected.
    """
    if any(not math.isfinite(x) or x<0 for x in (gap_shock_per_share,costs.bps,costs.slippage,costs.commission)):
        raise ValueError("cost and extra stop-gap shock must be finite and nonnegative")
    out={"seed":seed,"draws":draws,"gap_shock_per_share":gap_shock_per_share,
         "whole_shares":whole_shares,"lanes":[],"policy":"reference simulation, not live sizing or promotion"}
    for mode in ("strict","combined"):
        for cost_label,c in (("base",costs),("2x",costs.scaled(2))):
            ops=freeze(universe,plans,mode,rule,c)
            samples=week_resamples(ops,seed,draws)
            for capital,cap in LANES:
                for shock in (0.,gap_shock_per_share) if gap_shock_per_share>0 else (0.,):
                    rows=replay_sizing(ops,capital,cap,c,whole_shares=whole_shares,gap_shock_per_share=shock)
                    out["lanes"].append({"mode":mode,"costs":cost_label,"capital":capital,"risk_cap":cap,
                        "risk_fraction_start":cap/capital,"extra_stop_gap_per_share":shock,
                        "five_full_cap_losses_dollars":5*cap,
                        "five_full_cap_losses_fraction_start":5*cap/capital,
                        "stats":stats(rows,capital),
                        "stress":stress_resamples(samples,capital,cap,c,whole_shares=whole_shares,
                                                   gap_shock_per_share=shock),
                        "ledger":[asdict(r)|{"day":r.day.isoformat()} for r in rows]})
    return out
