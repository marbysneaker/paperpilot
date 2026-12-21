from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from helpers import make_bars, weekdays
from paperpilot.backtest import (
    CostModel, Period, max_drawdown, run_period, simulate, split_periods, strategy_targets,
)
from paperpilot.cli import DEFAULT_CSV, main
from paperpilot.data import DataError, PriceData, load_csv, parse_csv_text, validate_bars
from paperpilot.exchange_calendar import calendar_mismatches, holidays, is_session
from paperpilot.strategy import sma, week_end_flags, weekly_signals

ZERO = CostModel(bps=0.0, commission=0.0)


def run_rule(bars, start, end, window, costs=ZERO, capital=500.0, dividends=False):
    t, s = strategy_targets(bars, start, end, window)
    return simulate(bars, start, end, t, s, name="rule", capital=capital, costs=costs, dividends=dividends)


def run_bh(bars, start, end, costs=ZERO, capital=500.0, dividends=False):
    n = end - start + 1
    return simulate(bars, start, end, [True] * n, [None] * n, name="bh", capital=capital,
                    costs=costs, dividends=dividends)


# --------------------------------------------------------------------------- no same-close fills

def test_no_same_close_fills_on_bundled_data():
    data = load_csv(DEFAULT_CSV)
    ins, test = split_periods(data.bars, 200)
    for per in (ins, test):
        rep = run_period(data, per, capital=500, costs=CostModel(), stress_factor=2, dividends=True, window=200)
        rule = rep.results["base"]["weekly 200d rule"]
        signal_trades = [t for t in rule.trades if t.reason in ("signal", "entry")]
        assert signal_trades, "expected the rule to trade on the demo data"
        for t in signal_trades:
            assert t.signal_index is not None
            assert t.fill_index > t.signal_index
            assert t.fill_date > t.signal_date
            assert t.price == data.bars[t.fill_index].open
            if t.reason == "signal":
                # a change is filled at exactly the next session's open
                assert t.fill_index == t.signal_index + 1


def test_fill_uses_next_open_not_signal_close():
    # 5-day SMA; price rises, then crashes on a Friday close -> sell at Monday open
    dates = weekdays(date(2024, 1, 1), 20)  # Mon 2024-01-01 ...
    closes = [100 + i for i in range(14)] + [80, 79, 78, 77, 76, 75]
    opens = [c + 0.5 for c in closes]
    bars = make_bars(dates, closes, opens)
    # index 14 = Fri 2024-01-19 closes at 80, below SMA -> cash
    assert dates[14].weekday() == 4
    res = run_rule(bars, 5, 19, window=5)
    sells = [t for t in res.trades if t.side == "sell"]
    assert len(sells) == 1
    sell = sells[0]
    assert sell.signal_date == dates[14]
    assert sell.fill_date == dates[15]  # Monday
    assert sell.price == opens[15] != closes[14]


def test_future_prices_cannot_change_past_targets():
    data = load_csv(DEFAULT_CSV)
    bars = data.bars
    cut = 3000
    t1, s1 = strategy_targets(bars, 300, cut, 200)
    mutated = bars[: cut + 1] + [replace(b, open=b.open * 3, close=b.close * 0.2) for b in bars[cut + 1:]]
    t2, s2 = strategy_targets(mutated, 300, cut, 200)
    assert (t1, s1) == (t2, s2)


# --------------------------------------------------------------------------- holiday-shortened weeks

def test_good_friday_week_signals_on_thursday_and_fills_monday():
    good_friday = date(2024, 3, 29)
    dates = weekdays(date(2024, 3, 4), 25, skip={good_friday})
    flags = week_end_flags(dates)
    thursday = dates.index(date(2024, 3, 28))
    assert flags[thursday] is True
    assert dates[thursday + 1] == date(2024, 4, 1)  # Monday after Easter

    # Make the Thursday close the flip point: rising, then drop on Thursday
    closes = [100 + i for i in range(len(dates))]
    for k in range(thursday, len(dates)):
        closes[k] = 50.0 - k * 0.1
    bars = make_bars(dates, closes)
    res = run_rule(bars, 4, len(dates) - 1, window=3)
    sells = [t for t in res.trades if t.side == "sell"]
    assert len(sells) == 1
    assert sells[0].signal_date == date(2024, 3, 28)
    assert sells[0].fill_date == date(2024, 4, 1)


def test_monday_holiday_and_single_session_weeks():
    skip = {date(2024, 1, 15)}  # MLK Monday
    skip |= {date(2024, 1, 22), date(2024, 1, 23), date(2024, 1, 24), date(2024, 1, 25)}  # 1-session week
    dates = weekdays(date(2024, 1, 8), 12, skip=skip)
    flags = week_end_flags(dates)
    ends = [d for d, f in zip(dates, flags) if f]
    assert date(2024, 1, 19) in ends  # Tue-Fri week still ends Friday
    assert date(2024, 1, 26) in ends  # the only session that week is its week-end
    assert date(2024, 1, 12) in ends
    # exactly one week-end per ISO week (excluding the final, open-ended week)
    weeks = [d.isocalendar()[:2] for d in ends]
    assert len(weeks) == len(set(weeks))


def test_new_year_week_spanning_two_calendar_years():
    # Mon 2024-12-30, Tue 12-31, (Wed Jan 1 holiday), Thu 01-02, Fri 01-03 = one ISO week
    dates = weekdays(date(2024, 12, 23), 12, skip={date(2024, 12, 25), date(2025, 1, 1)})
    flags = week_end_flags(dates)
    assert flags[dates.index(date(2024, 12, 31))] is False
    assert flags[dates.index(date(2025, 1, 3))] is True


def test_last_session_in_data_is_never_a_signal():
    dates = weekdays(date(2024, 1, 1), 10)  # ends on a Friday
    assert dates[-1].weekday() == 4
    assert week_end_flags(dates)[-1] is False


# --------------------------------------------------------------------------- unchanged signals

def test_unchanged_signal_does_not_trade():
    dates = weekdays(date(2024, 1, 1), 60)
    bars = make_bars(dates, [100 + i for i in range(60)])  # always above its average
    sig = weekly_signals(bars, 5)
    assert len(sig) > 5 and all(sig.values())
    cm = CostModel(bps=10, commission=1.0)
    res = run_rule(bars, 5, 59, window=5, costs=cm)
    assert len(res.trades) == 1 and res.trades[0].side == "buy"
    # costs: one entry plus the end-of-period exit cost only
    assert res.total_costs == pytest.approx(res.trades[0].cost + res.exit_cost)


def test_unchanged_cash_signal_does_not_trade():
    dates = weekdays(date(2024, 1, 1), 40)
    bars = make_bars(dates, [200 - i for i in range(40)])
    res = run_rule(bars, 5, 39, window=5, costs=CostModel(bps=10, commission=1.0))
    assert res.trades == []
    assert res.final_value == pytest.approx(500.0)


def test_one_flip_means_exactly_one_more_trade():
    dates = weekdays(date(2024, 1, 1), 60)
    closes = [100 + i for i in range(30)] + [60 - i for i in range(30)]
    bars = make_bars(dates, closes)
    res = run_rule(bars, 5, 59, window=5)
    assert [t.side for t in res.trades] == ["buy", "sell"]


# --------------------------------------------------------------------------- costs, dividends, metrics

def test_doubled_costs_cost_about_twice_as_much():
    data = load_csv(DEFAULT_CSV)
    ins, _ = split_periods(data.bars, 200)
    rep = run_period(data, ins, capital=500, costs=CostModel(bps=5, commission=0.5), stress_factor=2,
                     dividends=False, window=200)
    base, stress = rep.results["base"], rep.results["2x costs"]
    for acct in ("weekly 200d rule", "buy and hold"):
        assert stress[acct].total_costs > 1.8 * base[acct].total_costs
        assert stress[acct].final_value < base[acct].final_value
    # cost does not change *when* the rule trades
    assert ([t.fill_date for t in base["weekly 200d rule"].trades]
            == [t.fill_date for t in stress["weekly 200d rule"].trades])


def test_dividends_treated_the_same_for_both_accounts():
    dates = weekdays(date(2024, 1, 1), 40)
    closes = [100 + i for i in range(20)] + [80 - i for i in range(20)]
    ex_long, ex_cash = dates[12], dates[35]
    bars = make_bars(dates, closes, dividends={ex_long: 1.0, ex_cash: 1.0})
    rule = run_rule(bars, 5, 39, window=5, dividends=True)
    bh = run_bh(bars, 5, 39, dividends=True)
    shares_rule = sum(t.shares for t in rule.trades if t.side == "buy" and t.fill_index < 12)
    shares_bh = sum(t.shares for t in bh.trades if t.side == "buy" and t.fill_index < 12)
    # rule is long on ex_long and in cash on ex_cash; B&H is long on both
    assert rule.dividends == pytest.approx(shares_rule * 1.0)
    assert bh.dividends > shares_bh * 1.0
    # turning dividends off removes them for both
    assert run_rule(bars, 5, 39, window=5, dividends=False).dividends == 0
    assert run_bh(bars, 5, 39, dividends=False).dividends == 0
    # by default dividend cash stays in cash: no buys without a signal change, in either account
    assert [t.reason for t in bh.trades] == ["entry"]
    assert all(t.reason != "reinvest" for t in rule.trades)


def test_dividend_reinvestment_is_opt_in_and_applies_to_both():
    dates = weekdays(date(2024, 1, 1), 40)
    closes = [100 + i for i in range(40)]  # rule stays long throughout
    ex = dates[20]
    bars = make_bars(dates, closes, dividends={ex: 1.0})
    t, s = strategy_targets(bars, 5, 39, 5)
    kw = dict(capital=500.0, costs=ZERO, dividends=True, reinvest_dividends=True)
    rule = simulate(bars, 5, 39, t, s, name="rule", **kw)
    bh = simulate(bars, 5, 39, [True] * 35, [None] * 35, name="bh", **kw)
    for res in (rule, bh):
        reinvest = [x for x in res.trades if x.reason == "reinvest"]
        # one sweep, at the open after the ex-date, with no signal attached
        assert len(reinvest) == 1
        assert reinvest[0].fill_index == dates.index(ex) + 1
        assert reinvest[0].signal_date is None


def test_buy_and_hold_math_without_costs():
    dates = weekdays(date(2024, 1, 1), 10)
    closes = [100, 110, 99, 120, 90, 95, 100, 105, 130, 125]
    bars = make_bars(dates, closes, opens=[100.0] * 10)
    r = run_bh(bars, 0, 9)
    assert r.final_value == pytest.approx(500 * 125 / 100)
    assert r.max_drawdown == pytest.approx((120 - 90) / 120)


def test_max_drawdown():
    assert max_drawdown([100, 120, 60, 130, 117]) == pytest.approx(0.5)
    assert max_drawdown([1, 2, 3]) == 0


def test_sma():
    assert sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]


# --------------------------------------------------------------------------- held-out split

def test_held_out_split_is_disjoint_and_independent():
    data = load_csv(DEFAULT_CSV)
    ins, test = split_periods(data.bars, 200, test_start=date(2020, 1, 1))
    assert ins.end + 1 == test.start
    assert data.bars[test.start].date >= date(2020, 1, 1) > data.bars[ins.end].date

    kw = dict(capital=500, costs=CostModel(), stress_factor=2, dividends=True, window=200)
    before = run_period(data, ins, **kw).results["base"]["weekly 200d rule"]
    # scramble everything in the test period: in-sample results must not move
    scrambled = PriceData(
        bars=data.bars[: test.start] + [replace(b, open=b.open * 5, close=b.close / 5)
                                         for b in data.bars[test.start:]],
        has_dividend_column=True,
    )
    after = run_period(scrambled, ins, **kw).results["base"]["weekly 200d rule"]
    assert after.final_value == before.final_value
    assert after.max_drawdown == before.max_drawdown
    assert all(t.fill_index <= ins.end for t in before.trades)


def test_split_rejects_test_start_before_tradable_data():
    data = load_csv(DEFAULT_CSV)
    with pytest.raises(ValueError):
        split_periods(data.bars, 200, test_start=date(2004, 2, 1))


# --------------------------------------------------------------------------- data + CLI

def test_bundled_csv_is_labeled_synthetic():
    data = load_csv(DEFAULT_CSV)
    assert data.synthetic and data.has_dividend_column
    assert "synthetic" in DEFAULT_CSV.name


def test_csv_validation():
    with pytest.raises(DataError):
        parse_csv_text("Date,Open\n2024-01-02,1\n")
    with pytest.raises(DataError):
        parse_csv_text("Date,Open,Close\n2024-01-03,1,1\n2024-01-02,1,1\n")
    with pytest.raises(DataError):
        parse_csv_text("Date,Open,Close\n2024-01-06,1,1\n")  # Saturday
    real = parse_csv_text("# real data\ndate,open,close\n2024-01-02,1,2\n")
    assert not real.synthetic and not real.has_dividend_column


def test_cli_runs_on_demo_data(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "SYNTHETIC" in out
    assert "IN-SAMPLE" in out and "HELD-OUT TEST" in out
    assert "2x costs" in out


def test_cli_json(capsys):
    import json
    assert main(["--json", "--dividends", "none", "--test-start", "2021-01-04"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["meta"]["synthetic"] is True
    assert [p["label"] for p in payload["periods"]] == ["in-sample", "held-out test"]
    assert payload["periods"][1]["start"] == "2021-01-04"
    for p in payload["periods"]:
        for scen in p["scenarios"].values():
            assert scen["buy and hold"]["dividends"] == 0


# --------------------------------------------------------------------------- exchange calendar

def _csv(dates):
    return "Date,Open,Close\n" + "".join(f"{d.isoformat()},100,100\n" for d in dates)


def test_missing_normal_friday_is_rejected_not_treated_as_holiday():
    # Fri 2024-03-15 is a normal session; dropping it must not look like a short week
    dates = [d for d in weekdays(date(2024, 3, 4), 20, skip={date(2024, 3, 29)}) if d != date(2024, 3, 15)]
    with pytest.raises(DataError, match="missing trading sessions.*2024-03-15"):
        parse_csv_text(_csv(dates))
    # the strategy layer refuses it too, even if the loader is bypassed
    bars = make_bars(dates, [100.0 + i for i in range(len(dates))])
    data = PriceData(bars=bars)
    with pytest.raises(DataError):
        run_period(data, Period("x", 5, len(bars) - 1), capital=500, costs=ZERO,
                   stress_factor=2, dividends=False, window=3)


def test_real_holiday_week_is_accepted():
    good_friday = date(2024, 3, 29)
    dates = weekdays(date(2024, 3, 4), 20, skip={good_friday})
    data = parse_csv_text(_csv(dates))
    assert len(data.bars) == 20


def test_row_on_a_holiday_is_rejected():
    dates = weekdays(date(2024, 3, 25), 6)  # includes Good Friday 2024-03-29
    with pytest.raises(DataError, match="closed"):
        parse_csv_text(_csv(dates))


def test_extra_closure_can_be_declared():
    hypothetical = date(2024, 3, 13)  # pretend an unscheduled closure
    dates = [d for d in weekdays(date(2024, 3, 4), 10) if d != hypothetical]
    with pytest.raises(DataError):
        parse_csv_text(_csv(dates))
    assert len(parse_csv_text(_csv(dates), extra_closures=[hypothetical]).bars) == 9


def test_nyse_calendar_rules():
    assert date(2025, 1, 9) in holidays(2025)          # Carter funeral
    assert date(2012, 10, 29) in holidays(2012)        # Sandy
    assert date(2026, 4, 3) in holidays(2026)          # Good Friday 2026
    assert date(2021, 7, 5) in holidays(2021)          # July 4 on Sunday -> Monday
    assert date(2020, 7, 3) in holidays(2020)          # July 4 on Saturday -> Friday
    assert is_session(date(2021, 12, 31))              # Saturday New Year's Day: not observed
    assert date(2023, 6, 19) in holidays(2023)         # Juneteenth
    assert is_session(date(2021, 6, 18))               # Juneteenth not yet observed in 2021
    assert is_session(date(1997, 1, 20))               # MLK Day not observed before 1998
    assert not is_session(date(1998, 1, 19))
    assert calendar_mismatches([date(2024, 1, 2), date(2024, 1, 4)]) == ([date(2024, 1, 3)], [])


# --------------------------------------------------------------------------- daily cadence

from paperpilot.strategy import daily_signals, signal_flags  # noqa: E402


def test_daily_flags_every_session_but_the_last():
    dates = weekdays(date(2024, 1, 1), 7)
    assert signal_flags(dates, "daily") == [True] * 6 + [False]
    assert signal_flags(dates, "weekly") == week_end_flags(dates)
    with pytest.raises(ValueError):
        signal_flags(dates, "hourly")


def test_daily_no_same_close_fills_on_bundled_data():
    data = load_csv(DEFAULT_CSV)
    for per in split_periods(data.bars, 200):
        rep = run_period(data, per, capital=500, costs=CostModel(), stress_factor=2, dividends=True,
                         window=200, cadences=("daily",))
        rule = rep.results["base"]["daily 200d rule"]
        changes = [t for t in rule.trades if t.reason == "signal"]
        assert changes
        for t in changes:
            # a change seen on close i is filled at exactly the open of session i + 1
            assert t.fill_index == t.signal_index + 1 and t.fill_date > t.signal_date
            assert t.price == data.bars[t.fill_index].open


def test_daily_acts_midweek_where_weekly_waits():
    # 5-day SMA; Tuesday's close drops below -> daily sells Wednesday open, weekly waits for Friday.
    dates = weekdays(date(2024, 1, 1), 20)  # Mon 2024-01-01 ...
    closes = [100 + i for i in range(11)] + [80] * 9  # index 11 = Tue 2024-01-16
    opens = [c + 0.5 for c in closes]
    bars = make_bars(dates, closes, opens)
    daily_t, daily_s = strategy_targets(bars, 5, 19, 5, "daily")
    daily = simulate(bars, 5, 19, daily_t, daily_s, name="d", capital=500, costs=ZERO, dividends=False)
    weekly = run_rule(bars, 5, 19, window=5)
    d_sell = next(t for t in daily.trades if t.side == "sell")
    w_sell = next(t for t in weekly.trades if t.side == "sell")
    assert d_sell.signal_date == dates[11] and d_sell.fill_date == dates[12]
    assert w_sell.signal_date == dates[14] and w_sell.fill_date == dates[15]  # Fri -> Mon


def test_daily_holiday_skips_to_next_session():
    # Good Friday 2024-03-29 closed: Thursday's daily signal fills Monday's open.
    gf = date(2024, 3, 29)
    dates = weekdays(date(2024, 3, 1), 25, skip={gf})
    closes = [100 + i for i in range(len(dates))]
    thu = dates.index(date(2024, 3, 28))
    closes[thu] = 50  # crash on Thursday close
    bars = make_bars(dates, closes)
    t, s = strategy_targets(bars, 5, len(dates) - 1, 5, "daily")
    res = simulate(bars, 5, len(dates) - 1, t, s, name="d", capital=500, costs=ZERO, dividends=False)
    sell = next(x for x in res.trades if x.side == "sell")
    assert sell.signal_date == date(2024, 3, 28) and sell.fill_date == date(2024, 4, 1)


def test_daily_unchanged_signal_does_not_trade():
    dates = weekdays(date(2024, 1, 1), 40)
    bars = make_bars(dates, [100 + i for i in range(40)])  # always above the SMA
    t, s = strategy_targets(bars, 5, 39, 5, "daily")
    res = simulate(bars, 5, 39, t, s, name="d", capital=500, costs=ZERO, dividends=False)
    assert [x.reason for x in res.trades] == ["entry"]
    assert len(daily_signals(bars, 5)) == 40 - 5  # every full-window session but the last


def test_both_cadences_share_periods_and_buy_and_hold():
    data = load_csv(DEFAULT_CSV)
    ins, test = split_periods(data.bars, 200)
    kw = dict(capital=500, costs=CostModel(), stress_factor=2, dividends=True, window=200)
    both = run_period(data, test, cadences=("weekly", "daily"), **kw)
    weekly_only = run_period(data, test, **kw)
    assert set(both.results["base"]) == {"weekly 200d rule", "daily 200d rule", "buy and hold"}
    for scen in both.results:
        for acct in ("weekly 200d rule", "buy and hold"):
            assert both.results[scen][acct].final_value == weekly_only.results[scen][acct].final_value
    with pytest.raises(ValueError):
        run_period(data, test, cadences=("hourly",), **kw)


def test_cli_cadence_option(capsys):
    assert main(["--cadence", "daily"]) == 0
    out = capsys.readouterr().out
    assert "daily 200d rule" in out and "weekly 200d rule" not in out
    assert main([]) == 0  # default: both side by side
    out = capsys.readouterr().out
    assert "daily 200d rule" in out and "weekly 200d rule" in out and "SYNTHETIC" in out
