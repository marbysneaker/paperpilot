"""Daily account simulation for the 200-day rule (weekly or daily cadence) and buy-and-hold.

Timeline for every session ``i`` in a period, identical for both accounts:

1. Open: the account trades toward its target position at ``bars[i].open``.
   For the rule the target comes from the most recent signal (week-end
   sessions for the weekly cadence, every session for the daily cadence)
   computed on a close *strictly before* session ``i``; so a signal is never
   filled on the close that produced it. By default the account trades only
   when its target changes (or on entry); dividend cash then stays in cash.
   Only if ``reinvest_dividends`` is on (same setting for both accounts) is
   idle cash of at least $1 swept into SPY at the open while the target is
   "hold SPY"; that is the one case of a buy without a signal change.
2. Dividends (if enabled): a cash dividend with ex-date ``i`` is credited for
   the shares held at the previous close (the ex-date entitlement, even if
   they were sold at this open).
3. Close: the account is marked to market at ``bars[i].close``.

At the end of a period each account is valued at the final close less a
hypothetical exit cost (same cost model) if it holds SPY, so both net returns
are fully after costs. Shares are fractional; cash earns 0%.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from paperpilot.data import Bar, PriceData, validate_bars
from paperpilot.strategy import CADENCES, rule_signals, weekly_signals

MIN_REINVEST = 1.0  # dollars; smaller idle cash balances are left in cash


@dataclass(frozen=True)
class CostModel:
    """Per-trade cost: ``bps`` of traded notional (spread + slippage) plus a flat commission."""

    bps: float = 5.0
    commission: float = 0.0

    def scaled(self, factor: float) -> "CostModel":
        return CostModel(bps=self.bps * factor, commission=self.commission * factor)

    def cost(self, notional: float) -> float:
        return notional * self.bps / 10_000.0 + self.commission


@dataclass(frozen=True)
class Trade:
    fill_date: date
    fill_index: int
    side: str  # "buy" or "sell"
    price: float
    shares: float
    notional: float
    cost: float
    reason: str  # "signal", "entry", "reinvest"
    signal_date: date | None = None
    signal_index: int | None = None


@dataclass
class Result:
    name: str
    start: date
    end: date
    initial_capital: float
    final_value: float
    max_drawdown: float
    trades: list[Trade]
    total_costs: float
    dividends: float
    exit_cost: float
    equity: list[tuple[date, float]] = field(repr=False, default_factory=list)

    @property
    def net_return(self) -> float:
        return self.final_value / self.initial_capital - 1.0

    @property
    def switches(self) -> int:
        return sum(1 for t in self.trades if t.reason in ("signal", "entry"))


def max_drawdown(values: list[float]) -> float:
    """Largest peak-to-trough decline as a positive fraction (0.25 = -25%)."""
    peak = float("-inf")
    worst = 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst


def simulate(
    bars: list[Bar],
    start: int,
    end: int,
    targets: list[bool],
    signal_sources: list[int | None],
    *,
    name: str,
    capital: float,
    costs: CostModel,
    dividends: bool,
    reinvest_dividends: bool = False,
) -> Result:
    """Run one account over bars[start..end] given its target at each session's open."""
    if not (0 <= start <= end < len(bars)):
        raise ValueError("bad period bounds")
    n = end - start + 1
    if len(targets) != n or len(signal_sources) != n:
        raise ValueError("targets/signal_sources must cover the period")

    cash = capital
    shares = 0.0
    trades: list[Trade] = []
    total_costs = 0.0
    divs = 0.0
    curve: list[float] = [capital]  # pre-open starting equity
    equity: list[tuple[date, float]] = []
    prev_target: bool | None = None

    for k, i in enumerate(range(start, end + 1)):
        bar = bars[i]
        shares_at_prev_close = shares

        # 1. trade at the open toward the target
        want = targets[k]
        src = signal_sources[k]
        if want:
            notional = (cash - costs.commission) / (1.0 + costs.bps / 10_000.0)
            is_new_position = shares == 0
            top_up = reinvest_dividends and notional >= MIN_REINVEST
            if notional > 0 and (is_new_position or top_up):
                fee = costs.cost(notional)
                bought = notional / bar.open
                cash -= notional + fee
                shares += bought
                total_costs += fee
                if not is_new_position:
                    reason = "reinvest"
                elif prev_target is None:
                    reason = "entry"
                else:
                    reason = "signal"
                trades.append(
                    Trade(
                        fill_date=bar.date, fill_index=i, side="buy", price=bar.open,
                        shares=bought, notional=notional, cost=fee, reason=reason,
                        signal_date=bars[src].date if src is not None and reason != "reinvest" else None,
                        signal_index=src if reason != "reinvest" else None,
                    )
                )
        elif shares > 0:
            notional = shares * bar.open
            fee = costs.cost(notional)
            cash += notional - fee
            total_costs += fee
            trades.append(
                Trade(
                    fill_date=bar.date, fill_index=i, side="sell", price=bar.open,
                    shares=shares, notional=notional, cost=fee,
                    reason="signal" if prev_target is not None else "entry",
                    signal_date=bars[src].date if src is not None else None,
                    signal_index=src,
                )
            )
            shares = 0.0
        prev_target = want

        # 2. dividends for shares held at the previous close (the ex-date entitlement);
        #    the cash is credited after the open, so it can be reinvested next session at the earliest
        if dividends and shares_at_prev_close > 0 and bar.dividend > 0:
            amount = shares_at_prev_close * bar.dividend
            cash += amount
            divs += amount

        # 3. mark to market at the close
        value = cash + shares * bar.close
        curve.append(value)
        equity.append((bar.date, value))

    exit_cost = costs.cost(shares * bars[end].close) if shares > 0 else 0.0
    final_value = curve[-1] - exit_cost
    curve_for_dd = curve[:-1] + [final_value]
    return Result(
        name=name,
        start=bars[start].date,
        end=bars[end].date,
        initial_capital=capital,
        final_value=final_value,
        max_drawdown=max_drawdown(curve_for_dd),
        trades=trades,
        total_costs=total_costs + exit_cost,
        dividends=divs,
        exit_cost=exit_cost,
        equity=equity,
    )


def rule_name(cadence: str) -> str:
    return f"{cadence} 200d rule"


def strategy_targets(
    bars: list[Bar], start: int, end: int, window: int, cadence: str = "weekly"
) -> tuple[list[bool], list[int | None]]:
    """Target at each open in [start, end] from the latest signal *before* it.

    Only bars[0..end] are examined, so nothing after the period can leak in.
    """
    visible = bars[: end + 1]
    signals = rule_signals(visible, window, cadence)
    targets: list[bool] = []
    sources: list[int | None] = []
    latest: int | None = None
    sig_iter = sorted(signals)
    p = 0
    for i in range(start, end + 1):
        # advance to the last signal index strictly less than i
        while p < len(sig_iter) and sig_iter[p] < i:
            latest = sig_iter[p]
            p += 1
        targets.append(signals[latest] if latest is not None else False)
        sources.append(latest)
    return targets, sources


@dataclass(frozen=True)
class Period:
    label: str
    start: int
    end: int


def first_tradable_index(bars: list[Bar], window: int) -> int:
    """First session that follows a week-end with a valid 200-day signal.

    The weekly cadence is used for every cadence, so the in-sample and held-out
    periods are identical whichever cadence is simulated (a daily signal is
    available no later than the first weekly one).
    """
    signals = weekly_signals(bars, window)
    if not signals:
        raise ValueError(f"not enough data: need more than {window} sessions plus a week-end")
    first = min(signals)
    if first + 1 >= len(bars):
        raise ValueError("no session after the first valid signal")
    return first + 1


def split_periods(
    bars: list[Bar],
    window: int,
    test_start: date | None = None,
    test_fraction: float = 0.3,
) -> tuple[Period, Period]:
    """Split into an earlier (in-sample) period and a later held-out test period.

    The two periods do not overlap; the in-sample period ends at the close
    before the test period's first session.
    """
    begin = first_tradable_index(bars, window)
    last = len(bars) - 1
    if test_start is None:
        if not 0 < test_fraction < 1:
            raise ValueError("test_fraction must be between 0 and 1")
        t = begin + int(round((last - begin + 1) * (1 - test_fraction)))
    else:
        t = next((i for i, b in enumerate(bars) if b.date >= test_start), None)
        if t is None:
            raise ValueError(f"test start {test_start} is after the last session")
    if t <= begin:
        raise ValueError(
            f"test period must start after the first tradable session {bars[begin].date}"
        )
    if t > last:
        raise ValueError("test period would be empty")
    return Period("in-sample", begin, t - 1), Period("held-out test", t, last)


@dataclass
class PeriodReport:
    period: Period
    start: date
    end: date
    results: dict[str, dict[str, Result]]  # scenario -> account -> Result


def run_period(
    data: PriceData,
    period: Period,
    *,
    capital: float,
    costs: CostModel,
    stress_factor: float,
    dividends: bool,
    window: int,
    reinvest_dividends: bool = False,
    cadences: tuple[str, ...] = ("weekly",),
) -> PeriodReport:
    # Truncate so the simulation cannot see any session after the period end.
    visible = data.slice(period.end).bars
    # Week-end detection assumes complete sessions; refuse data with calendar gaps.
    validate_bars(visible, data.extra_closures)
    if not cadences or any(c not in CADENCES for c in cadences):
        raise ValueError(f"cadences must be a non-empty subset of {CADENCES}")
    plans = {c: strategy_targets(visible, period.start, period.end, window, c) for c in cadences}
    n = period.end - period.start + 1
    scenarios = {"base": costs, f"{stress_factor:g}x costs": costs.scaled(stress_factor)}
    results: dict[str, dict[str, Result]] = {}
    for label, cm in scenarios.items():
        results[label] = {
            rule_name(c): simulate(
                visible, period.start, period.end, targets, sources,
                name=rule_name(c), capital=capital, costs=cm, dividends=dividends,
                reinvest_dividends=reinvest_dividends,
            )
            for c, (targets, sources) in plans.items()
        }
        results[label]["buy and hold"] = simulate(
                visible, period.start, period.end, [True] * n, [None] * n,
                name="buy and hold", capital=capital, costs=cm, dividends=dividends,
                reinvest_dividends=reinvest_dividends,
            )
    return PeriodReport(
        period=period, start=visible[period.start].date, end=visible[period.end].date, results=results
    )
