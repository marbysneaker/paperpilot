"""Cash-account backtest of the opening-range breakout, scanner vs SPY-only vs buy-and-hold.

Account model (same for every account):

- Cash account, long only, no margin, no shorting. Only *settled* cash can
  buy. A sale settles the next session (T+1), so a day's sale proceeds are
  not used again until the next session. With one trade per session that
  means the whole account is available every morning.
- Position size: the smaller of (a) what settled cash can buy after costs and
  (b) the size at which a stop-out loses ``loss_limit`` dollars after
  slippage and costs (risk-based sizing). A gap through the stop can lose
  more; the report shows the worst actual trade and day.
- Fractional shares by default (``whole_shares`` to floor to whole shares).
- Costs on every fill: ``bps`` of notional plus a flat ``commission``, and
  ``slippage`` dollars per share against the trader (buys fill higher, stop
  and time exits fill lower; a profit-target limit exit fills at the limit).
- Flat at every close: the day's equity is all cash.

Buy-and-hold SPY: buys with all capital at the first session's 09:30 open,
marked at each session's last regular-hours close, and is charged a sale at
the last close. Price only: minute bars carry no dividends, so buy-and-hold
is understated by SPY's dividend yield (about 1.2% a year); the intraday
accounts never hold over an ex-date, so dividends don't apply to them.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

from paperpilot.exchange_calendar import is_session
from paperpilot.intraday.bars import MinuteBar, SymbolData
from paperpilot.intraday.strategy import PICK_STRICT, RuleConfig, ScanConfig, Signal, find_entry, pick_with_fallback

MIN_NOTIONAL = 1.0
BENCHMARK = "SPY"


@dataclass(frozen=True)
class Costs:
    bps: float = 1.0           # per fill, of notional (exchange/regulatory fees, spread not in the bar)
    slippage: float = 0.01     # dollars per share, against the trader on market/stop fills
    commission: float = 0.0    # dollars per fill

    def scaled(self, f: float) -> "Costs":
        return Costs(self.bps * f, self.slippage * f, self.commission * f)

    def fee(self, notional: float) -> float:
        return notional * self.bps / 10_000.0 + self.commission


@dataclass(frozen=True)
class Trade:
    symbol: str
    day: date
    signal_ts: datetime
    entry_ts: datetime
    entry_price: float
    exit_ts: datetime
    exit_price: float
    shares: float
    stop: float
    target: float | None
    reason: str  # stop | target | time | last_bar
    pnl: float  # after fees; slippage is inside the prices
    fees: float
    slippage_cost: float
    pick_type: str = PICK_STRICT  # "strict", or "fallback" for the looser pick on days strict found nothing


def next_session(d: date, extra_closures=()) -> date:
    d += timedelta(days=1)
    while not is_session(d, extra_closures):
        d += timedelta(days=1)
    return d


def size_position(entry: float, stop: float, cash: float, loss_limit: float, costs: Costs,
                  whole_shares: bool = False) -> float:
    """Shares to buy: limited by settled cash and by a stop-out loss of at most ``loss_limit``."""
    if entry <= stop or cash <= 0:
        return 0.0
    stop_fill = max(stop - costs.slippage, 0.0)
    loss_per_share = (entry - stop_fill) + (entry + stop_fill) * costs.bps / 10_000.0
    by_risk = max(loss_limit - 2 * costs.commission, 0.0) / loss_per_share
    by_cash = max(cash - costs.commission, 0.0) / (entry * (1 + costs.bps / 10_000.0))
    shares = min(by_risk, by_cash)
    if whole_shares:
        shares = math.floor(shares)
    if shares * entry < MIN_NOTIONAL:
        return 0.0
    return shares


def simulate_trade(sig: Signal, bars: list[MinuteBar], rule: RuleConfig, cash: float, loss_limit: float,
                   costs: Costs, whole_shares: bool = False) -> Trade | None:
    fill_bar = bars[sig.fill_index]
    entry = fill_bar.open + costs.slippage
    stop = sig.or_low
    shares = size_position(entry, stop, cash, loss_limit, costs, whole_shares)
    if shares <= 0:
        return None
    risk = entry - stop
    target = entry + rule.target_r * risk if rule.target_r > 0 else None
    exit_at = rule.exit_time(sig.day)
    exit_px, exit_ts, reason = None, None, None
    for b in bars[sig.fill_index:]:
        if b.ts >= exit_at:
            exit_px, exit_ts, reason = b.open - costs.slippage, b.ts, "time"
            break
        if b.low <= stop:  # stop first if both are inside the bar (conservative)
            exit_px, exit_ts, reason = min(b.open, stop) - costs.slippage, b.ts, "stop"
            break
        if target is not None and b.high >= target:
            exit_px, exit_ts, reason = max(b.open, target), b.ts, "target"
            break
    if exit_px is None:  # data ended before the time exit
        last = bars[-1]
        exit_px, exit_ts, reason = last.close - costs.slippage, last.ts, "last_bar"
    exit_px = max(exit_px, 0.01)
    fees = costs.fee(shares * entry) + costs.fee(shares * exit_px)
    slip = shares * costs.slippage * (2 if reason != "target" else 1)
    pnl = shares * (exit_px - entry) - fees
    return Trade(sig.symbol, sig.day, sig.signal_ts, fill_bar.ts, entry, exit_ts, exit_px, shares, stop,
                 target, reason, pnl, fees, slip)


@dataclass
class Result:
    name: str
    start: date
    end: date
    capital: float
    final_value: float
    equity: list[tuple[date, float]]
    trades: list[Trade] = field(default_factory=list)
    picks: int = 0  # sessions where a symbol was selected (or always, for a fixed symbol)
    picks_by_type: dict[str, int] = field(default_factory=dict)  # scanner accounts: picks per pick_type
    fees: float = 0.0
    slippage_cost: float = 0.0

    @property
    def net_return(self) -> float:
        return self.final_value / self.capital - 1.0

    @property
    def max_drawdown(self) -> float:
        peak, worst = self.capital, 0.0
        for _, v in self.equity:
            peak = max(peak, v)
            worst = max(worst, (peak - v) / peak if peak > 0 else 0.0)
        return worst

    @property
    def worst_day(self) -> float:
        prev, worst = self.capital, 0.0
        for _, v in self.equity:
            worst = min(worst, v - prev)
            prev = v
        return worst

    @property
    def win_rate(self) -> float | None:
        return sum(t.pnl > 0 for t in self.trades) / len(self.trades) if self.trades else None

    @property
    def worst_trade(self) -> float:
        return min((t.pnl for t in self.trades), default=0.0)

    def by_pick_type(self) -> dict[str, dict]:
        """Picks, trades, wins and total P&L per pick_type, so strict and fallback stay separate."""
        out: dict[str, dict] = {}
        for kind in sorted(set(self.picks_by_type) | {t.pick_type for t in self.trades}):
            ts = [t for t in self.trades if t.pick_type == kind]
            out[kind] = {"picks": self.picks_by_type.get(kind, 0), "trades": len(ts),
                         "wins": sum(t.pnl > 0 for t in ts), "pnl": sum(t.pnl for t in ts),
                         "worst_trade": min((t.pnl for t in ts), default=0.0)}
        return out


def run_orb(universe: dict[str, SymbolData], dates: list[date], *, name: str, rule: RuleConfig,
            scan: ScanConfig, capital: float, costs: Costs, loss_limit: float, symbol: str | None = None,
            whole_shares: bool = False, extra_closures=(), fallback: bool = False) -> Result:
    """Simulate one account over ``dates``. ``symbol`` fixes the traded symbol; None uses the scanner.
    ``fallback``: on days the strict scan picks nothing, take the looser fallback pick (tagged)."""
    settled = capital
    pending: list[tuple[date, float]] = []
    equity: list[tuple[date, float]] = []
    trades: list[Trade] = []
    picks = 0
    picks_by_type: dict[str, int] = {}
    for d in dates:
        still = []
        for when, amt in pending:
            if when <= d:
                settled += amt
            else:
                still.append((when, amt))
        pending = still
        kind = PICK_STRICT
        if symbol is not None:
            chosen = symbol if d in universe[symbol].days else None
        else:
            c, kind = pick_with_fallback(universe, d, rule, scan, fallback)
            chosen = c.symbol if c else None
        if chosen is not None:
            picks += 1
            if symbol is None:
                picks_by_type[kind] = picks_by_type.get(kind, 0) + 1
            bars = universe[chosen].days[d]
            sig = find_entry(chosen, bars, d, rule)
            if sig is not None:
                t = simulate_trade(sig, bars, rule, settled, loss_limit, costs, whole_shares)
                if t is not None:
                    t = replace(t, pick_type=kind)
                    trades.append(t)
                    settled -= t.shares * t.entry_price + costs.fee(t.shares * t.entry_price)
                    pending.append((next_session(d, extra_closures),
                                    t.shares * t.exit_price - costs.fee(t.shares * t.exit_price)))
        equity.append((d, settled + sum(a for _, a in pending)))
    return Result(name=name, start=dates[0], end=dates[-1], capital=capital,
                  final_value=equity[-1][1], equity=equity, trades=trades, picks=picks,
                  picks_by_type=picks_by_type,
                  fees=sum(t.fees for t in trades), slippage_cost=sum(t.slippage_cost for t in trades))


def run_buy_and_hold(spy: SymbolData, dates: list[date], *, capital: float, costs: Costs) -> Result:
    first = spy.days[dates[0]][0]
    entry = first.open + costs.slippage
    shares = (capital - costs.commission) / (entry * (1 + costs.bps / 10_000.0))
    cash = capital - shares * entry - costs.fee(shares * entry)
    equity = [(d, cash + shares * spy.days[d][-1].close) for d in dates]
    exit_px = spy.days[dates[-1]][-1].close - costs.slippage
    final = cash + shares * exit_px - costs.fee(shares * exit_px)
    equity[-1] = (dates[-1], final)
    return Result(name="SPY buy and hold", start=dates[0], end=dates[-1], capital=capital,
                  final_value=final, equity=equity, picks=len(dates),
                  fees=costs.fee(shares * entry) + costs.fee(shares * exit_px),
                  slippage_cost=2 * shares * costs.slippage)


# --------------------------------------------------------------------------- periods

@dataclass(frozen=True)
class Period:
    label: str
    dates: tuple[date, ...]


def trading_dates(universe: dict[str, SymbolData]) -> list[date]:
    """Sessions where the benchmark (SPY) has bars; the backtest's clock."""
    if BENCHMARK not in universe:
        raise ValueError("SPY minute data is required (benchmark and clock)")
    return universe[BENCHMARK].dates


def split_periods(dates: list[date], warmup: int, test_start: date | None = None,
                  test_fraction: float = 0.3) -> tuple[Period, Period]:
    """In-sample then held-out test, after ``warmup`` sessions of scanner history."""
    if len(dates) <= warmup + 2:
        raise ValueError(f"need more than {warmup + 2} sessions of minute data, have {len(dates)}")
    usable = dates[warmup:]
    if test_start is None:
        if not 0 < test_fraction < 1:
            raise ValueError("test_fraction must be between 0 and 1")
        t = int(round(len(usable) * (1 - test_fraction)))
    else:
        t = bisect_right([d for d in usable], test_start - timedelta(days=1))
    if t <= 0 or t >= len(usable):
        raise ValueError("both the in-sample and the held-out period need at least one session")
    return Period("in-sample", tuple(usable[:t])), Period("held-out test", tuple(usable[t:]))


def truncate(universe: dict[str, SymbolData], end: date) -> dict[str, SymbolData]:
    """Copies holding only sessions up to ``end``, so a period cannot see later data."""
    return {s: SymbolData(s, {d: b for d, b in v.days.items() if d <= end}, v.synthetic)
            for s, v in universe.items()}


@dataclass
class PeriodReport:
    period: Period
    results: dict[str, dict[str, Result]]  # scenario -> account -> Result


def run_period(universe: dict[str, SymbolData], period: Period, *, rule: RuleConfig, scan: ScanConfig,
               capital: float, costs: Costs, stress_factor: float, loss_limit: float,
               whole_shares: bool = False, extra_closures=(), fallback: bool = False) -> PeriodReport:
    """``fallback`` adds a "scanner+fallback" account next to the strict scanner."""
    visible = truncate(universe, period.dates[-1])
    dates = list(period.dates)
    results = {}
    for label, c in {"base": costs, f"{stress_factor:g}x costs": costs.scaled(stress_factor)}.items():
        kw = dict(rule=rule, scan=scan, capital=capital, costs=c, loss_limit=loss_limit,
                  whole_shares=whole_shares, extra_closures=extra_closures)
        accts = {"scanner ORB": run_orb(visible, dates, name="scanner ORB", **kw)}
        if fallback:
            accts["scanner+fallback"] = run_orb(visible, dates, name="scanner+fallback", fallback=True, **kw)
        accts["SPY-only ORB"] = run_orb(visible, dates, name="SPY-only ORB", symbol=BENCHMARK, **kw)
        accts["SPY buy and hold"] = run_buy_and_hold(visible[BENCHMARK], dates, capital=capital, costs=c)
        results[label] = accts
    return PeriodReport(period, results)
